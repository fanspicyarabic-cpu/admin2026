"""Main Telegram Channel Manager bot built with aiogram v3 (Bot API only).

Features:
- Admin-only access guard enforced via ``ADMIN_IDS`` middleware.
- Target channel switching (``/setchannel``) with live permission check.
- Dynamic inline URL button management (``/addbtn``, ``/btns``, ``/delbtn``).
- Optional header/footer/companion template management (``/template``).
- Publishing from private chat: text, photo, video, document, audio, and
  debounced media groups (``media_group_id``).
- Post tracking and management (``/posts``, ``/editcaption``, ``/refreshbtns``,
  ``/delpost``).
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import signal
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiohttp import web

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatMemberStatus, ChatType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    ReplyParameters,
    TelegramObject,
)

from cleaner import (
    clean_text,
    is_within_limit,
    max_length_for,
    truncate_snippet,
    validate_button_url,
)
from config import Config, load_config
from db import (
    ArchiveItem,
    Button,
    Database,
    SETTING_COMPANION_TEXT,
    SETTING_FOOTER,
    SETTING_HEADER,
)
from subscribe_button import (
    DEFAULT_DELAY_SECONDS as SUB_DEFAULT_DELAY_SECONDS,
    DEFAULT_SUBSCRIBE_LABEL,
    SubscribeRangeStats,
    apply_subscribe_button_range,
    render_subscribe_range_summary,
    validate_subscribe_url,
)

logger = logging.getLogger(__name__)
edit_errors_logger = logging.getLogger("edit_errors")

ARCHIVE_ERROR_LOG_PATH = "edit_errors.log"
ARCHIVE_ERROR_SAMPLES_LIMIT = 10
BOT_REQUEST_TIMEOUT_SECONDS = 120.0


def _extract_keyboard_urls(keyboard: InlineKeyboardMarkup | None) -> str:
    """Return comma-separated URLs from an ``InlineKeyboardMarkup`` for logging."""
    if keyboard is None or not getattr(keyboard, "inline_keyboard", None):
        return "<none>"
    urls = [
        btn.url.strip()
        for row in keyboard.inline_keyboard
        for btn in row
        if btn.url
    ]
    return ",".join(urls) if urls else "<none>"


def _ensure_edit_error_logger() -> logging.Logger:
    """Attach a UTF-8 file handler for ``edit_errors.log`` once."""
    if not edit_errors_logger.handlers:
        handler = logging.FileHandler(ARCHIVE_ERROR_LOG_PATH, encoding="utf-8")
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        )
        edit_errors_logger.addHandler(handler)
        edit_errors_logger.setLevel(logging.INFO)
        edit_errors_logger.propagate = False
    return edit_errors_logger


def _log_edit_error(
    channel_id: str,
    message_id: int,
    kind: str,
    method: str,
    button_urls: str,
    error_detail: str,
) -> None:
    """Record exact Telegram edit error details (method + button URL) to console and ``edit_errors.log``."""
    line = (
        f"channel={channel_id} | msg_id={message_id} | kind={kind} | "
        f"method={method} | btn_urls={button_urls} | error={error_detail}"
    )
    logger.warning("Archive edit error: %s", line)
    _ensure_edit_error_logger().error("%s", line)

MAX_MEDIA_GROUP_ITEMS = 10
PENDING_CAPTION_TTL_SECONDS = 25.0
ARCHIVE_SCAN_DELAY_SECONDS = 0.25
ARCHIVE_EDIT_DELAY_SECONDS = 0.8
ARCHIVE_CHUNK_SIZE = 100
ARCHIVE_WARN_THRESHOLD = 100
ARCHIVE_MAX_RANGE = 10000
ARCHIVE_PROGRESS_INTERVAL = 25
ARCHIVE_MAX_FLOODWAIT_RETRIES = 3

_CHANNEL_USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,}$")
_CHANNEL_ID_RE = re.compile(r"^-?\d{5,}$")
_TG_MSG_LINK_RE = re.compile(
    r"(?i)^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?!\+|joinchat/)(?:[^/\s?#]+/)+(\d+)/?(?:[?#].*)?$"
)


# ----------------------------------------------------------------------
# FSM states & archive data types
# ----------------------------------------------------------------------
class EditArchiveStates(StatesGroup):
    """Conversation states for the interactive ``/scanarchive`` command."""

    waiting_start = State()
    waiting_end = State()
    confirm = State()


@dataclass
class ArchiveStats:
    """Counters summarizing an archive apply (``بدء التعديل``) run."""

    total: int = 0
    edited: int = 0
    album_caption_only: int = 0
    markup_only_edited: int = 0
    unchanged: int = 0
    missing: int = 0
    unsupported: int = 0
    failed: int = 0
    unsupported_samples: tuple[tuple[int, str], ...] = ()
    stopped_reason: str = ""


@dataclass
class ArchiveScanStats:
    """Counters summarizing an archive scan (``/scanarchive``) run."""

    total: int = 0
    scanned: int = 0
    single_posts: int = 0
    albums: int = 0
    album_items: int = 0
    album_members: int = 0
    needs_edit: int = 0
    clean: int = 0
    missing: int = 0
    other: int = 0
    failed: int = 0
    stopped_reason: str = ""


# ----------------------------------------------------------------------
# Helper functions (pure / testable without network access)
# ----------------------------------------------------------------------
def has_expected_buttons(
    reply_markup: InlineKeyboardMarkup | None,
    expected_buttons: list[Button],
) -> bool:
    """Return True if ``reply_markup`` contains every expected DB button."""
    if not expected_buttons:
        return True
    if reply_markup is None or not getattr(reply_markup, "inline_keyboard", None):
        return False
    present: set[tuple[str, str]] = set()
    for row in reply_markup.inline_keyboard:
        for btn in row:
            url = (btn.url or "").strip().rstrip("/").lower()
            label = (btn.text or "").strip()
            if url:
                present.add((label, url))
    expected = {
        (btn.label.strip(), btn.url.strip().rstrip("/").lower())
        for btn in expected_buttons
    }
    return expected.issubset(present)


def evaluate_archive_needs_edit(
    *,
    kind: str,
    original_text: str,
    cleaned_text: str,
    has_buttons: bool,
    expected_buttons: list[Button],
) -> tuple[bool, str]:
    """Determine whether a scanned single post or album head needs editing."""
    needs_caption = cleaned_text != original_text
    needs_buttons = bool(expected_buttons) and (not has_buttons)

    if kind == "text" and needs_caption and not cleaned_text:
        return False, "empty_after_clean"

    if needs_caption and needs_buttons:
        return True, "buttons+caption"
    if needs_caption:
        return True, "caption"
    if needs_buttons:
        return True, "buttons"
    return False, "clean"


def parse_message_id(raw: str) -> int | None:
    """Parse a positive Telegram message ID or ``t.me/.../<id>`` link.

    Accepts:
    - Plain positive integers (e.g. ``123``)
    - Public/private/topic links (e.g. ``https://t.me/channel/123``,
      ``t.me/c/1234567890/123``, ``https://t.me/channel/123?single``)
    """
    candidate = raw.strip()
    if not candidate:
        return None
    if candidate.isdigit():
        msg_id = int(candidate)
        return msg_id if msg_id > 0 else None
    match = _TG_MSG_LINK_RE.match(candidate)
    if match:
        msg_id = int(match.group(1))
        return msg_id if msg_id > 0 else None
    return None


def build_archive_cancel_keyboard() -> InlineKeyboardMarkup:
    """Inline cancel button shown during ``/scanarchive`` input steps."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ إلغاء | Cancel",
                    callback_data="archive:cancel",
                )
            ]
        ]
    )


def build_archive_confirm_keyboard() -> InlineKeyboardMarkup:
    """Inline confirmation buttons for applying scanned ``needs_edit`` items."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ بدء التعديل",
                    callback_data="archive:confirm",
                ),
                InlineKeyboardButton(
                    text="❌ إلغاء | Cancel",
                    callback_data="archive:cancel",
                ),
            ]
        ]
    )


def build_archive_resume_keyboard() -> InlineKeyboardMarkup:
    """Inline choices when an unfinished archive checkpoint exists."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="▶️ استكمال | Resume",
                    callback_data="archive:resume",
                ),
                InlineKeyboardButton(
                    text="🆕 فحص جديد | New Scan",
                    callback_data="archive:new",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ إلغاء | Cancel",
                    callback_data="archive:cancel",
                )
            ],
        ]
    )


def render_archive_scan_summary(
    channel_id: str,
    start_id: int,
    end_id: int,
    scan: ArchiveScanStats,
    *,
    finished: bool = True,
) -> str:
    """Format a bilingual progress or completion report for ``/scanarchive``."""
    title = (
        "🔎 <b>اكتمل فحص الأرشيف | Archive Scan Finished</b>"
        if finished
        else "⏳ <b>جارٍ فحص الأرشيف... | Scanning Archive...</b>"
    )
    if scan.stopped_reason and finished:
        title = "⚠️ <b>توقف فحص الأرشيف | Archive Scan Stopped</b>"
    lines = [
        title,
        "",
        f"• <b>القناة | Channel:</b> <code>{html.escape(channel_id)}</code>",
        f"• <b>النطاق | Range:</b> <code>{start_id}</code> → <code>{end_id}</code> ({scan.scanned}/{scan.total})",
        f"• <b>منشورات مفردة | Single posts:</b> {scan.single_posts}",
        f"• <b>ألبومات (رأس) | Albums (head):</b> {scan.albums}",
        f"• <b>عناصر ألبوم قابلة للتعديل | Album items:</b> {scan.album_items}",
        f"• <b>عناصر ثانوية غير قابلة للزر | album_member:</b> {scan.album_members}",
        f"• <b>تحتاج تعديل | needs_edit:</b> <b>{scan.needs_edit}</b>",
        f"• <b>سليمة | Clean:</b> {scan.clean}",
        f"• <b>محذوف/غير موجود | Missing:</b> {scan.missing}",
        f"• <b>أخرى | Other:</b> {scan.other}",
    ]
    if scan.failed:
        lines.append(f"• <b>فشل الفحص | Scan failed:</b> {scan.failed}")
    if finished and scan.needs_edit > 0 and not scan.stopped_reason:
        est_seconds = int(scan.needs_edit * ARCHIVE_EDIT_DELAY_SECONDS)
        lines.append(
            f"\n⏱ <b>الوقت التقريبي للتعديل:</b> ~{est_seconds} ثانية "
            f"(فاصل {ARCHIVE_EDIT_DELAY_SECONDS}s، حفظ نقاط توقف كل {ARCHIVE_CHUNK_SIZE} رسالة)."
        )
        lines.append("اضغط <b>✅ بدء التعديل</b> لتطبيق التعديلات أو <b>❌ إلغاء</b>.")
    elif finished and scan.needs_edit == 0 and not scan.stopped_reason:
        lines.append("\n✨ جميع المنشورات المفحوصة نظيفة ومحدثة بالفعل.")
    if scan.stopped_reason:
        lines.append(f"\n<b>السبب | Reason:</b> {scan.stopped_reason}")
        lines.append("<i>تم حفظ التقدم — أرسل /scanarchive للاستكمال.</i>")
    return "\n".join(lines)


def render_archive_summary(
    channel_id: str,
    start_id: int,
    end_id: int,
    stats: ArchiveStats,
    *,
    finished: bool = True,
) -> str:
    """Format a bilingual progress or final report for the apply phase."""
    title = (
        "✅ <b>اكتمل تعديل الأرشيف | Archive Edit Finished</b>"
        if finished
        else "⏳ <b>جارٍ تعديل الأرشيف... | Editing Archive...</b>"
    )
    if stats.stopped_reason and finished:
        title = "⚠️ <b>توقف تعديل الأرشيف | Archive Edit Stopped</b>"
    processed = (
        stats.edited
        + stats.markup_only_edited
        + stats.unchanged
        + stats.unsupported
        + stats.failed
    )
    range_total = max(0, end_id - start_id + 1)
    skipped_in_scan = max(0, range_total - stats.total)
    lines = [
        title,
        "",
        f"• <b>القناة | Channel:</b> <code>{html.escape(channel_id)}</code>",
        (
            f"• <b>النطاق | Range:</b> <code>{start_id}</code> → <code>{end_id}</code> "
            f"({range_total} رسالة | قابلة للتعديل needs_edit: {stats.total} | "
            f"تخطي بالفحص: {skipped_in_scan})"
        ),
        f"• <b>التقدم | Progress:</b> {processed}/{stats.total}",
        f"• <b>edited (نص/وصف/رأس ألبوم):</b> {stats.edited}",
    ]
    if stats.album_caption_only:
        lines.append(
            f"  └ ألبوم (تم تنظيف الوصف؛ رفض تيليجرام الزر): {stats.album_caption_only}"
        )
    lines.extend(
        [
            f"• <b>markup_only_edited (زر فقط):</b> {stats.markup_only_edited}",
            f"• <b>unchanged (نظيفة مسبقاً بدون تغيير):</b> {stats.unchanged}",
            f"• <b>missing (محذوف/غير موجود):</b> {stats.missing}",
            f"• <b>unsupported (غير مدعوم/مقيد):</b> {stats.unsupported}",
            f"• <b>failed (فشل غير متوقع):</b> {stats.failed}",
        ]
    )
    if stats.unsupported_samples:
        lines.append(
            f"\n<b>أمثلة unsupported | Sample errors ({len(stats.unsupported_samples)}):</b>"
        )
        for msg_id, reason in stats.unsupported_samples[:ARCHIVE_ERROR_SAMPLES_LIMIT]:
            short_reason = html.escape(truncate_snippet(reason, 110))
            lines.append(f"  • msg <code>{msg_id}</code>: {short_reason}")
        lines.append(f"<i>التفاصيل الكاملة في ملف <code>{ARCHIVE_ERROR_LOG_PATH}</code></i>")
    if stats.stopped_reason:
        lines.append(f"\n<b>السبب | Reason:</b> {stats.stopped_reason}")
        lines.append("<i>تم حفظ التقدم — أرسل /scanarchive للاستكمال.</i>")
    return "\n".join(lines)
def validate_channel_identifier(raw: str) -> str | None:
    """Validate a channel ``@username`` or numeric ID (e.g. ``-1001234567890``)."""
    candidate = raw.strip()
    if _CHANNEL_USERNAME_RE.match(candidate) or _CHANNEL_ID_RE.match(candidate):
        return candidate
    return None


def build_inline_keyboard(buttons: list[Button]) -> InlineKeyboardMarkup | None:
    """Build an ``InlineKeyboardMarkup`` grouping buttons by ``row_order``."""
    if not buttons:
        return None
    rows_map: OrderedDict[int, list[InlineKeyboardButton]] = OrderedDict()
    for btn in buttons:
        rows_map.setdefault(btn.row_order, []).append(
            InlineKeyboardButton(text=btn.label, url=btn.url)
        )
    return InlineKeyboardMarkup(inline_keyboard=list(rows_map.values()))


def build_menu_keyboard() -> InlineKeyboardMarkup:
    """Return the main admin control inline keyboard for ``/start``."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📊 الحالة | Status", callback_data="menu:status"
                ),
                InlineKeyboardButton(
                    text="🔗 الأزرار | Buttons", callback_data="menu:btns"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗂 المنشورات | Posts", callback_data="menu:posts"
                ),
                InlineKeyboardButton(
                    text="📝 القالب | Template", callback_data="menu:template"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❓ مساعدة | Help", callback_data="menu:help"
                ),
            ],
        ]
    )


def format_telegram_error(exc: Exception) -> str:
    """Translate common Telegram Bot API errors into clear bilingual messages."""
    if isinstance(exc, TelegramRetryAfter):
        return (
            f"⏳ تم تجاوز حد الطلبات، حاول بعد {exc.retry_after} ثانية. | "
            f"Rate limited by Telegram; retry in {exc.retry_after}s."
        )
    if isinstance(exc, TelegramForbiddenError):
        return (
            "🚫 البوت لا يملك صلاحية الوصول أو النشر في القناة. "
            "تأكد من إضافته كمشرف بصلاحيات النشر/التعديل/الحذف. | "
            "Forbidden: ensure the bot is a channel admin with post/edit/delete rights."
        )
    if isinstance(exc, TelegramNotFound):
        return (
            "❓ القناة أو الرسالة غير موجودة. | "
            "Target channel or message was not found."
        )
    if isinstance(exc, TelegramBadRequest):
        detail = exc.message or str(exc)
        low = detail.lower()
        if "message is too long" in low or "caption is too long" in low:
            return (
                "⚠️ النص أو الوصف أطول من الحد المسموح به في تيليجرام "
                "(4096 للنص، 1024 للوسائط). | "
                "Text/caption exceeds Telegram limits (4096 text, 1024 media caption)."
            )
        if "message is not modified" in low:
            return (
                "ℹ️ المحتوى أو الأزرار مطابقة لما هو منشور بالفعل. | "
                "Message content or buttons are already identical."
            )
        if "message can't be edited" in low or "there is no caption" in low:
            return (
                "⚠️ لا يمكن تعديل هذه الرسالة (قد تكون قديمة، أو عنصر ألبوم غير قابل للتعديل). | "
                "This message cannot be edited (too old, non-bot post, or unsupported album item)."
            )
        if "button_url_invalid" in low:
            return (
                "⚠️ رابط الزر غير صالح لتيليجرام. استخدم http:// أو https://. | "
                "Invalid button URL rejected by Telegram."
            )
        if "not enough rights" in low:
            return (
                "🚫 البوت لا يملك الصلاحيات الكافية لتنفيذ العملية في القناة. | "
                "Bot lacks sufficient admin permissions in the channel."
            )
        if "chat not found" in low:
            return (
                "❓ لم يتم العثور على القناة. تحقق من المعرف أو أضف البوت كمشرف. | "
                "Channel not found. Verify the ID/username and add the bot as admin."
            )
        if "message to delete not found" in low:
            return (
                "ℹ️ الرسالة محذوفة مسبقاً من القناة. | "
                "Message was already deleted from the channel."
            )
        return f"⚠️ خطأ من تيليجرام | Telegram error: {html.escape(detail)}"
    if isinstance(exc, TelegramAPIError):
        return f"⚠️ خطأ في واجهة تيليجرام | Telegram API error: {html.escape(str(exc))}"
    return f"⚠️ خطأ غير متوقع | Unexpected error: {html.escape(str(exc))}"


def _extract_media_kind(message: Message) -> tuple[str, str] | None:
    """Return ``(kind, file_id)`` for supported media messages, else ``None``."""
    if message.photo:
        return ("photo", message.photo[-1].file_id)
    if message.video:
        return ("video", message.video.file_id)
    if message.document:
        return ("document", message.document.file_id)
    if message.audio:
        return ("audio", message.audio.file_id)
    return None


def format_bold_html(
    text: str | None,
    *,
    max_length: int = 1024,
) -> str:
    """Format cleaned plain text strictly as safe bold HTML (``<b>...</b>``).

    - Normalizes line endings and collapses excessive blank lines.
    - Escapes HTML special characters so literal ``<``, ``>``, ``&`` never break
      ``parse_mode="HTML"``.
    - Safely truncates plain text *before* escaping so neither HTML tags nor
      entities are ever cut mid-token, keeping ``len("<b>...</b>") <= max_length``.
    """
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in raw.split("\n")]
    normalized = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not normalized:
        return ""

    # Wrapper length is len("<b></b>") == 7.
    budget = max(0, int(max_length) - 7)
    if budget <= 0:
        return ""

    escaped = html.escape(normalized)
    if len(escaped) <= budget:
        return f"<b>{escaped}</b>"

    # Binary search the longest prefix whose escaped form (+ ellipsis) fits.
    ellipsis = "…"
    low, high = 0, len(normalized)
    best = ""
    while low <= high:
        mid = (low + high) // 2
        candidate = normalized[:mid].rstrip()
        if candidate:
            candidate_escaped = html.escape(candidate + ellipsis)
        else:
            candidate_escaped = ""
        if len(candidate_escaped) <= budget:
            best = candidate_escaped
            low = mid + 1
        else:
            high = mid - 1
    return f"<b>{best}</b>" if best else ""


def _build_input_media(
    kind: str,
    file_id: str,
    caption: str | None = None,
    *,
    parse_mode: str | None = None,
) -> InputMediaPhoto | InputMediaVideo | InputMediaDocument | InputMediaAudio:
    """Construct an aiogram ``InputMedia*`` object with optional caption."""
    kwargs: dict[str, Any] = {"media": file_id}
    if caption is not None:
        kwargs["caption"] = caption
        kwargs["parse_mode"] = parse_mode
    if kind == "photo":
        return InputMediaPhoto(**kwargs)
    if kind == "video":
        return InputMediaVideo(**kwargs)
    if kind == "document":
        return InputMediaDocument(**kwargs)
    if kind == "audio":
        return InputMediaAudio(**kwargs)
    raise ValueError(f"Unsupported media kind: {kind}")


def _validate_album_compatibility(kinds: list[str]) -> str | None:
    """Ensure media group item types match Telegram Bot API grouping rules."""
    unique = set(kinds)
    if len(kinds) > MAX_MEDIA_GROUP_ITEMS:
        return (
            f"⚠️ يدعم تيليجرام حتى {MAX_MEDIA_GROUP_ITEMS} عناصر في الألبوم الواحد "
            f"(تم استلام {len(kinds)}). | "
            f"Telegram supports up to {MAX_MEDIA_GROUP_ITEMS} items per media group "
            f"(received {len(kinds)})."
        )
    if "document" in unique and len(unique) > 1:
        return (
            "⚠️ لا يمكن خلط الملفات (Documents) مع الصور أو الفيديو في ألبوم واحد. | "
            "Documents cannot be mixed with photos/videos in one media group."
        )
    if "audio" in unique and len(unique) > 1:
        return (
            "⚠️ لا يمكن خلط الصوتيات (Audio) مع أنواع أخرى في ألبوم واحد. | "
            "Audio files cannot be mixed with other media types in one media group."
        )
    return None


# ----------------------------------------------------------------------
# Admin access middleware
# ----------------------------------------------------------------------
class AdminGuardMiddleware(BaseMiddleware):
    """Restrict all bot commands, messages, and callbacks to ``ADMIN_IDS``."""

    def __init__(self, config: Config) -> None:
        self._config = config

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # Only process private chat interactions; silently ignore channels/groups.
        if isinstance(event, Message):
            if event.chat.type != ChatType.PRIVATE:
                return None
            user_id = event.from_user.id if event.from_user else None
            if not self._config.is_admin(user_id):
                await event.answer(
                    "🚫 غير مصرح لك باستخدام هذا البوت.\n"
                    "Unauthorized: this bot is restricted to configured admins."
                )
                logger.warning("Blocked unauthorized private message from user_id=%s", user_id)
                return None
        elif isinstance(event, CallbackQuery):
            if event.message and event.message.chat.type != ChatType.PRIVATE:
                return None
            user_id = event.from_user.id if event.from_user else None
            if not self._config.is_admin(user_id):
                await event.answer("🚫 غير مصرح | Unauthorized", show_alert=True)
                logger.warning("Blocked unauthorized callback from user_id=%s", user_id)
                return None
        return await handler(event, data)


# ----------------------------------------------------------------------
# Debounced media group buffer
# ----------------------------------------------------------------------
class MediaGroupBuffer:
    """Buffers incoming ``media_group_id`` items before publishing as one album."""

    def __init__(
        self,
        debounce_seconds: float,
        on_flush: Callable[[list[Message]], Awaitable[None]],
    ) -> None:
        self._debounce_seconds = debounce_seconds
        self._on_flush = on_flush
        self._buckets: dict[tuple[int, str], list[Message]] = {}
        self._tasks: dict[tuple[int, str], asyncio.Task[None]] = {}

    async def add(self, message: Message) -> None:
        """Queue a media group item and reset its flush timer."""
        if not message.media_group_id:
            return
        key = (message.chat.id, message.media_group_id)
        self._buckets.setdefault(key, []).append(message)

        existing = self._tasks.pop(key, None)
        if existing is not None and not existing.done():
            existing.cancel()

        self._tasks[key] = asyncio.create_task(self._delayed_flush(key))

    async def _delayed_flush(self, key: tuple[int, str]) -> None:
        try:
            await asyncio.sleep(self._debounce_seconds)
        except asyncio.CancelledError:
            return

        messages = self._buckets.pop(key, [])
        self._tasks.pop(key, None)
        if not messages:
            return
        messages.sort(key=lambda msg: msg.message_id)
        try:
            await self._on_flush(messages)
        except Exception:
            logger.exception("Unhandled error while flushing media group %s", key)

    async def cancel_all(self) -> None:
        """Cancel any pending flush timers on shutdown."""
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._buckets.clear()


# ----------------------------------------------------------------------
# Pending standalone caption buffer (PENDING_CAPTIONS) with short TTL
# ----------------------------------------------------------------------
@dataclass
class PendingCaption:
    """Temporarily buffered cleaned text waiting for a following media/album."""

    cleaned_text: str
    origin_message: Message
    created_at: float


class PendingCaptionBuffer:
    """In-memory per-user/chat TTL buffer (``PENDING_CAPTIONS``) for standalone text.

    When a plain text message arrives, its cleaned text is held for
    ``ttl_seconds`` (default 25s). If a photo/video/document/audio or media
    group arrives from the same ``user_id`` (or ``chat_id``) before expiry, the
    text is popped and merged as a bold HTML caption. Otherwise, when the TTL
    expires, ``on_expire`` publishes it as a standalone post.
    """

    def __init__(
        self,
        ttl_seconds: float,
        on_expire: Callable[[PendingCaption], Awaitable[None]],
    ) -> None:
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._on_expire = on_expire
        self.PENDING_CAPTIONS: dict[int, PendingCaption] = {}
        self._tasks: dict[int, asyncio.Task[None]] = {}

    @staticmethod
    def key_for(message: Message) -> int:
        """Return the isolation key (``from_user.id`` if present, else ``chat.id``)."""
        if message.from_user is not None:
            return message.from_user.id
        return message.chat.id

    async def set(self, message: Message, cleaned_text: str) -> None:
        """Store cleaned text for TTL; flush any previous pending text first."""
        key = self.key_for(message)
        previous = self.pop(key)
        if previous is not None:
            await self._safe_expire(previous)

        entry = PendingCaption(
            cleaned_text=cleaned_text,
            origin_message=message,
            created_at=asyncio.get_running_loop().time(),
        )
        self.PENDING_CAPTIONS[key] = entry
        self._tasks[key] = asyncio.create_task(self._expire_after_ttl(key, entry))

    def pop(self, key: int) -> PendingCaption | None:
        """Pop and cancel the pending caption for ``key``, if any."""
        task = self._tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        return self.PENDING_CAPTIONS.pop(key, None)

    def has_pending(self, key: int) -> bool:
        """Return True if a non-expired pending caption exists for ``key``."""
        return key in self.PENDING_CAPTIONS

    async def _expire_after_ttl(self, key: int, expected: PendingCaption) -> None:
        try:
            await asyncio.sleep(self._ttl_seconds)
        except asyncio.CancelledError:
            return
        current = self.PENDING_CAPTIONS.get(key)
        if current is not expected:
            return
        self.PENDING_CAPTIONS.pop(key, None)
        self._tasks.pop(key, None)
        await self._safe_expire(expected)

    async def _safe_expire(self, entry: PendingCaption) -> None:
        try:
            await self._on_expire(entry)
        except Exception:
            logger.exception("Unhandled error publishing expired pending caption")

    async def cancel_all(self) -> None:
        """Cancel all active TTL timers on shutdown."""
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self.PENDING_CAPTIONS.clear()


def _resolve_publish_keyboard(db: Database, config: Config | None = None) -> InlineKeyboardMarkup | None:
    """Return configured DB inline buttons plus the pinned Store button without duplicates.

    Always preserves:
    1. The channel subscribe button(s) from DB (or ``config.default_sub_url`` fallback).
    2. The pinned "فتح المتجر" button linking to ``STORE_BUTTON_URL``
       (default ``https://t.me/fanspic_bot/vip``).
    """
    store_label = (
        config.store_button_label
        if (config is not None and config.store_button_label)
        else "فتح المتجر"
    )
    store_url = (
        config.store_button_url
        if (config is not None and config.store_button_url)
        else "https://t.me/fanspic_bot/vip"
    )
    store_url_norm = store_url.rstrip("/").lower()

    rows: list[list[InlineKeyboardButton]] = []
    seen_urls: set[str] = set()

    db_keyboard = build_inline_keyboard(db.list_buttons())
    if db_keyboard is not None:
        for row in db_keyboard.inline_keyboard:
            copied_row: list[InlineKeyboardButton] = []
            for btn in row:
                if btn.url:
                    seen_urls.add(btn.url.strip().rstrip("/").lower())
                copied_row.append(btn.model_copy(deep=True))
            if copied_row:
                rows.append(copied_row)
    elif config is not None and config.default_sub_url:
        sub_url = validate_subscribe_url(config.default_sub_url)
        if sub_url:
            label = config.default_sub_text.strip() or DEFAULT_SUBSCRIBE_LABEL
            rows.append([InlineKeyboardButton(text=label, url=sub_url)])
            seen_urls.add(sub_url.rstrip("/").lower())

    if store_url_norm not in seen_urls:
        rows.append([InlineKeyboardButton(text=store_label, url=store_url)])

    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _merge_caption_parts(*parts: str | None) -> str:
    """Join non-empty cleaned caption parts with a single blank line."""
    non_empty = [p.strip() for p in parts if p and p.strip()]
    return "\n\n".join(non_empty)


# ----------------------------------------------------------------------
# Bot text renderers
# ----------------------------------------------------------------------
def render_help_text() -> str:
    """Return bilingual help documentation for bot commands."""
    return (
        "<b>🤖 مدير قناة تيليجرام | Telegram Channel Manager</b>\n\n"
        "<b>الأوامر الأساسية | Commands:</b>\n"
        "• <code>/start</code> أو <code>/help</code> — القائمة الرئيسية والتعليمات\n"
        "• <code>/setchannel &lt;id&gt;</code> — تحديد القناة المستهدفة (<code>@username</code> أو <code>-100...</code>)\n"
        "• <code>/addbtn &lt;label | url&gt;</code> — إضافة زر رابط (اختياري: <code>| row</code>)\n"
        "• <code>/btns</code> — عرض جميع الأزرار الحالية\n"
        "• <code>/delbtn &lt;id&gt;</code> — حذف زر بالمعرف\n"
        "• <code>/template</code> — عرض/تعديل الترويسة والتذييل ونص الأزرار المرافق\n"
        "• <code>/posts [limit]</code> — عرض أحدث المنشورات المسجلة\n"
        "• <code>/editcaption &lt;key&gt; &lt;new_text&gt;</code> — تنظيف وتحديث نص/وصف منشور\n"
        "• <code>/scanarchive</code> (أو <code>/editarchive</code>) — فحص وتنظيف الأرشيف وتحديث الأزرار (يدعم الألبومات)\n"
        "• <code>/addsubrange &lt;start&gt; &lt;end&gt; [delay] [url | label]</code> — إضافة زر اشتراك فقط عبر <code>edit_message_reply_markup</code> دون تعديل النص\n"
        "• <code>/refreshbtns &lt;key&gt;</code> — تطبيق الأزرار الحالية على منشور قائم\n"
        "• <code>/delpost &lt;key&gt;</code> — حذف منشور من القناة وقاعدة البيانات\n"
        "• <code>/cancel</code> — إلغاء العملية التفاعلية الحالية\n\n"
        "<b>النشر | Publishing:</b>\n"
        "أرسل هنا في الخاص نصاً، صورة، فيديو، ملف، صوت، أو ألبوم وسائط (Media Group). "
        "سيتم تنظيف الروابط و<code>@mentions</code> ودمج النص المنفصل مع المنشور/الألبوم التالي "
        "بخط عريض (<code>&lt;b&gt;...&lt;/b&gt;</code>) مع زر الاشتراك مباشرة على الرسائل الفردية، "
        "وبعد الألبومات في رسالة مستقلة تحتوي على الزر فقط (بدون نص إضافي)."
    )


def render_status_text(db: Database) -> str:
    """Return a concise HTML status summary of active settings."""
    channel_id = db.get_channel_id()
    buttons = db.list_buttons()
    posts = db.list_posts(limit=100)
    header, footer, companion = db.get_templates()
    ch_display = html.escape(channel_id) if channel_id else "<i>غير محددة | Not set</i>"
    return (
        "<b>📊 حالة البوت | Bot Status</b>\n\n"
        f"• <b>القناة | Channel:</b> <code>{ch_display}</code>\n"
        f"• <b>الأزرار | Buttons:</b> {len(buttons)}\n"
        f"• <b>المنشورات المتتبعة | Tracked posts:</b> {len(posts)}\n"
        f"• <b>ترويسة | Header:</b> {'✅' if header else '—'}\n"
        f"• <b>تذييل | Footer:</b> {'✅' if footer else '—'}\n"
        f"• <b>نص الأزرار للألبوم | Companion text:</b> {html.escape(truncate_snippet(companion, 40))}"
    )


def render_buttons_view(db: Database) -> tuple[str, InlineKeyboardMarkup | None]:
    """Return formatted buttons list and inline quick-delete keyboard."""
    buttons = db.list_buttons()
    if not buttons:
        return (
            "📭 لا توجد أزرار حالياً | No buttons configured.\n"
            "أضف زراً باستخدام:\n<code>/addbtn اشتراك | https://t.me/channel</code>",
            None,
        )
    lines = ["<b>🔗 الأزرار الحالية | Current Buttons:</b>\n"]
    kb_rows: list[list[InlineKeyboardButton]] = []
    for btn in buttons:
        lines.append(
            f"• <b>#{btn.id}</b> (صف/row {btn.row_order}): "
            f"{html.escape(btn.label)}\n  <code>{html.escape(btn.url)}</code>"
        )
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text=f"🗑 حذف #{btn.id} ({truncate_snippet(btn.label, 20)})",
                    callback_data=f"delbtn:{btn.id}",
                )
            ]
        )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


def render_posts_text(db: Database, limit: int = 15) -> str:
    """Return a formatted list of recent tracked posts."""
    posts = db.list_posts(limit=limit)
    if not posts:
        return (
            "📭 لا توجد منشورات مسجلة بعد | No tracked posts yet.\n"
            "أرسل رسالة أو وسيطاً هنا للنشر في القناة."
        )
    lines = [f"<b>🗂 أحدث المنشورات | Recent Posts ({len(posts)}):</b>\n"]
    for post in posts:
        kind_icon = "🖼" if post.is_media else "📝"
        snippet = html.escape(truncate_snippet(post.caption, 55))
        lines.append(
            f"• {kind_icon} <code>{html.escape(post.post_key)}</code> "
            f"| msg <code>{post.message_id}</code>\n  {snippet}"
        )
    lines.append(
        "\nاستخدم <code>/editcaption &lt;key&gt; &lt;new_text&gt;</code> أو "
        "<code>/refreshbtns &lt;key&gt;</code> أو <code>/delpost &lt;key&gt;</code>."
    )
    return "\n".join(lines)


def render_template_text(db: Database) -> str:
    """Return the current template settings formatted as HTML."""
    header, footer, companion = db.get_templates()
    header_disp = html.escape(header) if header else "<i>فارغ | empty</i>"
    footer_disp = html.escape(footer) if footer else "<i>فارغ | empty</i>"
    comp_disp = html.escape(companion) if companion else "<i>فارغ | empty</i>"
    return (
        "<b>📝 إعدادات القالب | Template Settings</b>\n\n"
        f"• <b>Header:</b>\n{header_disp}\n\n"
        f"• <b>Footer:</b>\n{footer_disp}\n\n"
        f"• <b>Companion text (for media groups):</b>\n{comp_disp}\n\n"
        "<b>الاستخدام | Usage:</b>\n"
        "• <code>/template header نص الترويسة</code>\n"
        "• <code>/template footer نص التذييل</code>\n"
        "• <code>/template companion نص رسالة الأزرار</code>\n"
        "• <code>/template clear header|footer|all</code>"
    )


# ----------------------------------------------------------------------
# Publishing & permission helpers
# ----------------------------------------------------------------------
async def _check_channel_permissions(bot: Bot, channel_id: str) -> str:
    """Verify bot membership and posting rights in ``channel_id``."""
    try:
        chat = await bot.get_chat(channel_id)
        me = await bot.get_me()
        member = await bot.get_chat_member(channel_id, me.id)
    except Exception as exc:
        return f"⚠️ تم الحفظ لكن تعذر التحقق من الصلاحيات:\n{format_telegram_error(exc)}"

    title = html.escape(chat.title or channel_id)
    if member.status == ChatMemberStatus.CREATOR:
        return f"✅ القناة: <b>{title}</b> — البوت مالك القناة بصلاحيات كاملة."
    if member.status == ChatMemberStatus.ADMINISTRATOR:
        can_post = getattr(member, "can_post_messages", False)
        can_edit = getattr(member, "can_edit_messages", False)
        can_delete = getattr(member, "can_delete_messages", False)
        perms = (
            f"نشر/Post: {'✅' if can_post else '❌'} | "
            f"تعديل/Edit: {'✅' if can_edit else '❌'} | "
            f"حذف/Delete: {'✅' if can_delete else '❌'}"
        )
        prefix = "✅" if (can_post and can_edit and can_delete) else "⚠️"
        return f"{prefix} القناة: <b>{title}</b>\n{perms}"
    return (
        f"⚠️ البوت ليس مشرفاً في <b>{title}</b>. "
        "أضفه كمشرف مع صلاحيات النشر والتعديل والحذف. | "
        "Bot is not an admin in this channel."
    )


def _length_error_message(*, is_media: bool, length: int) -> str:
    """Build a bilingual length-limit warning."""
    limit = max_length_for(is_media=is_media)
    label_ar = "الوصف" if is_media else "النص"
    label_en = "caption" if is_media else "text"
    return (
        f"⚠️ {label_ar} بعد التنظيف والقالب أطول من الحد المسموح "
        f"({length}/{limit}). يرجى اختصاره والمحاولة مجدداً. | "
        f"Cleaned {label_en} exceeds Telegram's limit ({length}/{limit})."
    )


async def _publish_standalone_text(
    bot: Bot,
    db: Database,
    message: Message,
    cleaned_text: str,
    *,
    config: Config | None = None,
) -> None:
    """Publish a standalone cleaned text message (e.g. after TTL expiration)."""
    channel_id = db.get_channel_id()
    if not channel_id:
        await message.answer(
            "⚠️ لم يتم تحديد القناة المستهدفة بعد. استخدم <code>/setchannel &lt;id&gt;</code>.\n"
            "No target channel set yet. Use <code>/setchannel &lt;id&gt;</code>."
        )
        return

    keyboard = _resolve_publish_keyboard(db, config)
    btn_urls = _extract_keyboard_urls(keyboard)
    bold_text = format_bold_html(cleaned_text, max_length=4096)
    if not bold_text:
        await message.answer(
            "⚠️ النص أصبح فارغاً بعد حذف الروابط والإشارات.\n"
            "Text became empty after cleaning URLs and @mentions."
        )
        return

    try:
        sent = await _call_with_retry(
            lambda: bot.send_message(
                chat_id=channel_id,
                text=bold_text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        )
        post = db.record_post(
            channel_id=channel_id,
            message_id=sent.message_id,
            is_media=False,
            caption=cleaned_text,
        )
    except Exception as exc:
        _log_edit_error(channel_id, 0, "text", "send_message", btn_urls, repr(exc))
        await message.answer(format_telegram_error(exc))
        return

    await message.answer(
        f"✅ تم نشر النص في القناة | Published!\n"
        f"• <b>Key:</b> <code>{post.post_key}</code>\n"
        f"• <b>Message ID:</b> <code>{post.message_id}</code>\n"
        f"• <b>Channel:</b> <code>{html.escape(channel_id)}</code>"
    )


async def _publish_single_message(
    bot: Bot,
    db: Database,
    message: Message,
    *,
    config: Config | None = None,
    pending_captions: PendingCaptionBuffer | None = None,
) -> None:
    """Clean and publish a single text or media message to the active channel.

    When ``pending_captions`` is provided:
    - A standalone text message is cleaned and buffered until TTL expires.
    - A single media message consumes any pending text for the same user/chat,
      merges it with the media's own caption, formats it strictly as bold HTML
      (<= 1024 chars), and attaches the subscribe inline button.
    """
    channel_id = db.get_channel_id()
    if not channel_id:
        await message.answer(
            "⚠️ لم يتم تحديد القناة المستهدفة بعد. استخدم <code>/setchannel &lt;id&gt;</code>.\n"
            "No target channel set yet. Use <code>/setchannel &lt;id&gt;</code>."
        )
        return

    header, footer, _ = db.get_templates()
    keyboard = _resolve_publish_keyboard(db, config)
    btn_urls = _extract_keyboard_urls(keyboard)
    media_info = _extract_media_kind(message)

    try:
        if media_info is None:
            if not message.text:
                await message.answer(
                    "⚠️ نوع الرسالة غير مدعوم. أرسل نصاً أو صورة أو فيديو أو ملف أو صوت.\n"
                    "Unsupported message type."
                )
                return
            cleaned = clean_text(message.text, header=header, footer=footer)
            if not cleaned:
                await message.answer(
                    "⚠️ النص أصبح فارغاً بعد حذف الروابط والإشارات.\n"
                    "Text became empty after cleaning URLs and @mentions."
                )
                return
            if not is_within_limit(cleaned, is_media=False):
                await message.answer(_length_error_message(is_media=False, length=len(cleaned)))
                return

            if pending_captions is not None:
                await pending_captions.set(message, cleaned)
                await message.answer(
                    f"🕒 تم حفظ النص مؤقتاً ({int(pending_captions._ttl_seconds)} ثانية).\n"
                    "أرسل الملف أو الألبوم الآن لدمجه كوصف <b>عريض (Bold)</b> مع زر الاشتراك، "
                    "أو انتظر انتهاء المهلة ليُنشر كنص منفصل."
                )
                return

            await _publish_standalone_text(bot, db, message, cleaned, config=config)
            return

        kind, file_id = media_info
        merged_from_pending = False
        pending_entry: PendingCaption | None = None
        if pending_captions is not None:
            pending_entry = pending_captions.pop(pending_captions.key_for(message))

        own_caption_clean = clean_text(message.caption, header="", footer="")
        pending_text = pending_entry.cleaned_text if pending_entry is not None else ""
        if pending_text:
            merged_from_pending = True
            combined_plain = _merge_caption_parts(pending_text, own_caption_clean)
        else:
            combined_plain = clean_text(message.caption, header=header, footer=footer)

        bold_caption = format_bold_html(combined_plain, max_length=1024) if combined_plain else ""
        caption_arg = bold_caption if bold_caption else None
        caption_parse_mode = ParseMode.HTML if caption_arg else None

        if kind == "photo":
            sent = await _call_with_retry(
                lambda: bot.send_photo(
                    chat_id=channel_id,
                    photo=file_id,
                    caption=caption_arg,
                    parse_mode=caption_parse_mode,
                    reply_markup=keyboard,
                )
            )
        elif kind == "video":
            sent = await _call_with_retry(
                lambda: bot.send_video(
                    chat_id=channel_id,
                    video=file_id,
                    caption=caption_arg,
                    parse_mode=caption_parse_mode,
                    reply_markup=keyboard,
                )
            )
        elif kind == "document":
            sent = await _call_with_retry(
                lambda: bot.send_document(
                    chat_id=channel_id,
                    document=file_id,
                    caption=caption_arg,
                    parse_mode=caption_parse_mode,
                    reply_markup=keyboard,
                )
            )
        else:
            sent = await _call_with_retry(
                lambda: bot.send_audio(
                    chat_id=channel_id,
                    audio=file_id,
                    caption=caption_arg,
                    parse_mode=caption_parse_mode,
                    reply_markup=keyboard,
                )
            )
        post = db.record_post(
            channel_id=channel_id,
            message_id=sent.message_id,
            is_media=True,
            caption=combined_plain,
        )
    except Exception as exc:
        method_name = f"send_{media_info[0]}" if media_info else "send_message"
        _log_edit_error(
            channel_id, 0, media_info[0] if media_info else "text", method_name, btn_urls, repr(exc)
        )
        await message.answer(format_telegram_error(exc))
        return

    merge_note = "\n• <b>الدمج:</b> تم دمج النص المنفصل بخط <b>Bold</b>" if merged_from_pending else ""
    await message.answer(
        f"✅ تم النشر في القناة | Published!{merge_note}\n"
        f"• <b>Key:</b> <code>{post.post_key}</code>\n"
        f"• <b>Message ID:</b> <code>{post.message_id}</code>\n"
        f"• <b>Channel:</b> <code>{html.escape(channel_id)}</code>"
    )


async def _publish_media_group(
    bot: Bot,
    db: Database,
    messages: list[Message],
    *,
    config: Config | None = None,
    pending_captions: PendingCaptionBuffer | None = None,
) -> None:
    """Flush and publish a buffered Telegram media group (album).

    Consumes any pending standalone text for the same user/chat, merges it with
    the album's caption, formats it strictly as bold HTML (<= 1024 chars), and
    attaches it ONLY to the first album item. Never passes ``reply_markup``
    inside ``send_media_group``. When inline buttons exist, sends a standalone
    follow-up message containing the button only (no text like "Quick Links").
    Any ``reply_markup`` rejection is logged to ``edit_errors.log`` without
    stopping the batch.
    """
    origin = messages[0]
    channel_id = db.get_channel_id()
    if not channel_id:
        await origin.answer(
            "⚠️ لم يتم تحديد القناة المستهدفة بعد. استخدم <code>/setchannel &lt;id&gt;</code>.\n"
            "No target channel set yet. Use <code>/setchannel &lt;id&gt;</code>."
        )
        return

    media_pairs: list[tuple[str, str]] = []
    for msg in messages:
        info = _extract_media_kind(msg)
        if info is None:
            await origin.answer(
                "⚠️ يحتوي الألبوم على عنصر غير مدعوم. | Media group contains an unsupported item."
            )
            return
        media_pairs.append(info)

    compatibility_error = _validate_album_compatibility([k for k, _ in media_pairs])
    if compatibility_error:
        await origin.answer(compatibility_error)
        return

    pending_entry: PendingCaption | None = None
    if pending_captions is not None:
        pending_entry = pending_captions.pop(pending_captions.key_for(origin))

    raw_caption = next((m.caption for m in messages if m.caption), None)
    header, footer, _ = db.get_templates()
    merged_from_pending = False

    if pending_entry is not None and pending_entry.cleaned_text:
        merged_from_pending = True
        own_clean = clean_text(raw_caption, header="", footer="")
        combined_plain = _merge_caption_parts(pending_entry.cleaned_text, own_clean)
    else:
        combined_plain = clean_text(raw_caption, header=header, footer=footer)

    bold_caption = format_bold_html(combined_plain, max_length=1024) if combined_plain else ""

    # Attach the bold HTML caption ONLY to the first album element (idx == 0).
    media_group = [
        _build_input_media(
            kind,
            file_id,
            caption=bold_caption if (idx == 0 and bold_caption) else None,
            parse_mode=ParseMode.HTML if (idx == 0 and bold_caption) else None,
        )
        for idx, (kind, file_id) in enumerate(media_pairs)
    ]

    keyboard = _resolve_publish_keyboard(db, config)
    btn_urls = _extract_keyboard_urls(keyboard)

    try:
        sent_messages = await _call_with_retry(
            lambda: bot.send_media_group(
                chat_id=channel_id,
                media=media_group,
            )
        )
    except Exception as exc:
        _log_edit_error(channel_id, 0, "media_group", "send_media_group", btn_urls, repr(exc))
        await origin.answer(format_telegram_error(exc))
        return

    # Telegram Bot API forbids reply_markup inside send_media_group and rejects
    # empty/whitespace-only text (including \u2800) with "text must be non-empty".
    # Send a clean button-only message using "👇" (no "روابط مهمة | Quick Links").
    companion_id: int | None = None
    markup_note = ""
    first_msg_id = sent_messages[0].message_id
    if keyboard is not None:
        # Validate that inline URLs have no spaces/newlines and start with https://t.me/
        valid_rows: list[list[InlineKeyboardButton]] = []
        invalid_urls: list[str] = []
        for row in keyboard.inline_keyboard:
            clean_row: list[InlineKeyboardButton] = []
            for btn in row:
                if btn.url is None:
                    clean_row.append(btn)
                    continue
                cleaned_url = btn.url.strip()
                if validate_subscribe_url(cleaned_url):
                    clean_row.append(
                        InlineKeyboardButton(text=btn.text, url=cleaned_url)
                    )
                else:
                    invalid_urls.append(cleaned_url)
            if clean_row:
                valid_rows.append(clean_row)

        if invalid_urls:
            _log_edit_error(
                channel_id,
                first_msg_id,
                "media_group",
                "validate_subscribe_url",
                ",".join(invalid_urls),
                f"chat_id={channel_id} first_message_id={first_msg_id} invalid_urls={invalid_urls}",
            )

        clean_keyboard = (
            InlineKeyboardMarkup(inline_keyboard=valid_rows) if valid_rows else None
        )
        clean_btn_urls = _extract_keyboard_urls(clean_keyboard)
        button_only_text = "•"

        if clean_keyboard is None:
            markup_note = (
                "\n⚠️ <i>لم تُرسل رسالة زر الاشتراك لأن الرابط لا يبدأ بـ <code>https://t.me/</code> "
                "أو يحتوي مسافات (سُجّل في <code>edit_errors.log</code>).</i>"
            )
        else:
            last_error: str | None = None
            # Attempt 1: send as a reply to first_msg_id with allow_sending_without_reply=True
            try:
                comp_msg = await _call_with_retry(
                    lambda: bot.send_message(
                        chat_id=channel_id,
                        text=button_only_text,
                        parse_mode=None,
                        reply_markup=clean_keyboard,
                        reply_parameters=ReplyParameters(
                            message_id=first_msg_id,
                            allow_sending_without_reply=True,
                        ),
                    ),
                    max_retries=1,
                )
                companion_id = comp_msg.message_id
            except TelegramBadRequest as exc:
                detail = exc.message or str(exc)
                if "button_url_invalid" in detail.lower():
                    last_error = f"attempt1_reply: {detail}"
                else:
                    # Attempt 2 (fallback): retry immediately without reply_parameters
                    try:
                        comp_msg = await _call_with_retry(
                            lambda: bot.send_message(
                                chat_id=channel_id,
                                text=button_only_text,
                                parse_mode=None,
                                reply_markup=clean_keyboard,
                            ),
                            max_retries=1,
                        )
                        companion_id = comp_msg.message_id
                    except Exception as exc2:
                        last_error = f"attempt1_reply: {detail} | attempt2_no_reply: {exc2!r}"
            except Exception as exc:
                last_error = f"attempt1_reply: {exc!r}"

            if companion_id is None and last_error is not None:
                _log_edit_error(
                    channel_id,
                    first_msg_id,
                    "media_group",
                    "send_message_button_only",
                    clean_btn_urls,
                    (
                        f"chat_id={channel_id} | first_message_id={first_msg_id} | "
                        f"text={button_only_text!r} | url={clean_btn_urls} | {last_error}"
                    ),
                )
                markup_note = (
                    "\n⚠️ <i>تم نشر الألبوم، لكن تعذر إرسال رسالة زر الاشتراك "
                    "(سُجّل السبب الكامل في <code>edit_errors.log</code>).</i>"
                )

    post = db.record_post(
        channel_id=channel_id,
        message_id=sent_messages[0].message_id,
        is_media=True,
        caption=combined_plain,
        extra_message_ids=[m.message_id for m in sent_messages[1:]],
        companion_message_id=companion_id,
    )

    merge_note = "\n• <b>الدمج:</b> تم دمج النص المنفصل بخط <b>Bold</b> على أول عنصر" if merged_from_pending else ""
    btn_note = (
        f"\n• <b>زر الاشتراك:</b> رسالة مستقلة بالزر فقط (<code>{companion_id}</code>)"
        if companion_id is not None
        else ""
    )
    await origin.answer(
        f"✅ تم نشر الألبوم ({len(sent_messages)} عناصر) | Media group published!{merge_note}{btn_note}\n"
        f"• <b>Key:</b> <code>{post.post_key}</code>\n"
        f"• <b>First Message ID:</b> <code>{post.message_id}</code>{markup_note}"
    )


async def _call_with_retry(
    coro_factory: Callable[[], Awaitable[Any]],
    *,
    max_retries: int = ARCHIVE_MAX_FLOODWAIT_RETRIES,
) -> Any:
    """Execute a Telegram API call with automatic ``TelegramRetryAfter`` backoff."""
    attempt = 0
    while True:
        try:
            return await coro_factory()
        except TelegramRetryAfter as exc:
            if attempt >= max_retries:
                raise
            attempt += 1
            wait_for = max(1, int(exc.retry_after) + 1)
            logger.warning(
                "Telegram FloodWait (attempt %d/%d); sleeping %ss",
                attempt,
                max_retries,
                wait_for,
            )
            await asyncio.sleep(wait_for)


def _is_not_modified_error(detail: str) -> bool:
    """Return True for both spaced and underscore Telegram not-modified errors."""
    low = detail.lower()
    return "message is not modified" in low or "message_not_modified" in low


def _is_not_found_error(detail: str) -> bool:
    """Return True for missing/deleted Telegram message errors."""
    low = detail.lower()
    return any(
        needle in low
        for needle in (
            "message to forward not found",
            "message_to_forward_not_found",
            "message to edit not found",
            "message_to_edit_not_found",
            "message_id_invalid",
            "message not found",
        )
    )


def _is_unsupported_edit_error(detail: str) -> bool:
    """Return True when Telegram rejects an edit due to message age/type limits."""
    low = detail.lower()
    return any(
        needle in low
        for needle in (
            "message can't be edited",
            "there is no caption",
            "there is no text",
            "reply markup",
            "reply_markup",
            "media_group",
            "can't edit",
            "message_edit_time_expired",
        )
    )


async def _probe_markup_editable(
    bot: Bot,
    channel_id: str,
    msg_id: int,
    current_markup: InlineKeyboardMarkup | None,
) -> tuple[bool, str]:
    """Safely test whether ``edit_message_reply_markup`` is accepted without changing content."""
    try:
        await _call_with_retry(
            lambda: bot.edit_message_reply_markup(
                chat_id=channel_id,
                message_id=msg_id,
                reply_markup=current_markup,
            )
        )
        return True, ""
    except TelegramForbiddenError:
        raise
    except TelegramBadRequest as exc:
        detail = exc.message or str(exc)
        if _is_not_modified_error(detail):
            return True, ""
        return False, detail
    except Exception as exc:
        return False, str(exc)


def _stats_from_scan_summary(
    summary: dict[str, int],
    *,
    total: int,
    scanned: int,
    failed: int = 0,
    stopped_reason: str = "",
) -> ArchiveScanStats:
    """Build an ``ArchiveScanStats`` snapshot from SQLite aggregates."""
    return ArchiveScanStats(
        total=total,
        scanned=scanned,
        single_posts=summary["single_posts"],
        albums=summary["albums"],
        album_items=summary["album_items"],
        album_members=summary["album_members"],
        needs_edit=summary["needs_edit"],
        clean=summary["clean"],
        missing=summary["missing"],
        other=summary["other"],
        failed=failed,
        stopped_reason=stopped_reason,
    )


def _stats_from_apply_summary(
    db: Database,
    channel_id: str,
    start_id: int,
    end_id: int,
    *,
    total: int,
    stopped_reason: str = "",
) -> ArchiveStats:
    """Build an ``ArchiveStats`` snapshot from SQLite aggregates."""
    counts = db.get_archive_apply_summary(channel_id, start_id, end_id)
    samples = tuple(
        db.get_archive_error_samples(
            channel_id,
            start_id,
            end_id,
            status="unsupported",
            limit=ARCHIVE_ERROR_SAMPLES_LIMIT,
        )
    )
    return ArchiveStats(
        total=total,
        edited=counts["edited"],
        album_caption_only=counts["album_caption_only"],
        markup_only_edited=counts["markup_only_edited"],
        unchanged=counts["unchanged"],
        missing=counts["missing"],
        unsupported=counts["unsupported"],
        failed=counts["failed"],
        unsupported_samples=samples,
        stopped_reason=stopped_reason,
    )


async def _run_archive_scan(
    bot: Bot,
    db: Database,
    *,
    admin_chat_id: int,
    channel_id: str,
    start_id: int,
    end_id: int,
    status_message: Message,
    delay_seconds: float = ARCHIVE_SCAN_DELAY_SECONDS,
    resume_from_id: int | None = None,
) -> ArchiveScanStats:
    """Scan ``start_id..end_id`` with SQLite checkpoints, treating albums & media as first-class.

    Secondary items of a ``media_group_id`` are NEVER pre-skipped when they have
    a caption; they are only classified as ``album_member`` if they have no
    caption AND Telegram explicitly rejects a safe no-op
    ``edit_message_reply_markup`` probe.
    """
    expected_buttons = db.list_buttons()
    total = end_id - start_id + 1

    if resume_from_id is None:
        db.clear_archive_items(channel_id, start_id, end_id)
        begin_id = start_id
        last_scanned_id = start_id - 1
    else:
        begin_id = max(start_id, resume_from_id + 1)
        last_scanned_id = max(start_id - 1, resume_from_id)

    db.upsert_archive_job(
        channel_id=channel_id,
        start_id=start_id,
        end_id=end_id,
        phase="scanning",
        last_scanned_id=last_scanned_id,
        last_applied_id=0,
    )

    current_group_id: str | None = None
    current_album_head_id: int | None = None
    if resume_from_id is not None:
        prev_item = db.get_archive_item(channel_id, resume_from_id)
        if prev_item is not None and prev_item.media_group_id is not None:
            current_group_id = prev_item.media_group_id
            current_album_head_id = prev_item.album_head_id
    stopped_reason = ""
    scan_failed = 0

    for msg_id in range(begin_id, end_id + 1):
        idx = msg_id - start_id + 1
        temp_msg: Message | None = None
        try:
            temp_msg = await _call_with_retry(
                lambda mid=msg_id: bot.forward_message(
                    chat_id=admin_chat_id,
                    from_chat_id=channel_id,
                    message_id=mid,
                    disable_notification=True,
                )
            )
        except TelegramForbiddenError as exc:
            scan_failed += 1
            stopped_reason = format_telegram_error(exc)
            logger.warning("Archive scan stopped (Forbidden) at msg_id=%s: %s", msg_id, exc)
            break
        except TelegramNotFound:
            current_group_id = None
            current_album_head_id = None
            db.upsert_archive_item(
                channel_id=channel_id,
                message_id=msg_id,
                media_group_id=None,
                kind="missing",
                album_head_id=None,
                original_text="",
                cleaned_text="",
                has_expected_buttons=False,
                needs_edit=False,
                reason="missing",
                status="missing",
            )
        except TelegramBadRequest as exc:
            detail = exc.message or str(exc)
            low = detail.lower()
            if _is_not_found_error(detail):
                current_group_id = None
                current_album_head_id = None
                db.upsert_archive_item(
                    channel_id=channel_id,
                    message_id=msg_id,
                    media_group_id=None,
                    kind="missing",
                    album_head_id=None,
                    original_text="",
                    cleaned_text="",
                    has_expected_buttons=False,
                    needs_edit=False,
                    reason="missing",
                    status="missing",
                )
            elif "protected content" in low or "can't be forwarded" in low:
                scan_failed += 1
                stopped_reason = (
                    "🚫 القناة تحظر إعادة التوجيه (Protected Content)، لذا لا يمكن لـ Bot API "
                    "قراءة نصوص الأرشيف. | Channel has protected content enabled; Bot API "
                    "cannot inspect archive messages."
                )
                break
            else:
                current_group_id = None
                current_album_head_id = None
                db.upsert_archive_item(
                    channel_id=channel_id,
                    message_id=msg_id,
                    media_group_id=None,
                    kind="other",
                    album_head_id=None,
                    original_text="",
                    cleaned_text="",
                    has_expected_buttons=False,
                    needs_edit=False,
                    reason="other",
                    status="skipped",
                    error=detail,
                )
        except Exception as exc:
            logger.exception("Unexpected error scanning archive msg_id=%s", msg_id)
            scan_failed += 1
            db.upsert_archive_item(
                channel_id=channel_id,
                message_id=msg_id,
                media_group_id=None,
                kind="other",
                album_head_id=None,
                original_text="",
                cleaned_text="",
                has_expected_buttons=False,
                needs_edit=False,
                reason="scan_error",
                status="failed",
                error=str(exc),
            )

        if temp_msg is not None:
            try:
                mg_id = temp_msg.media_group_id
                has_media = any(
                    (
                        temp_msg.photo,
                        temp_msg.video,
                        temp_msg.document,
                        temp_msg.audio,
                        temp_msg.animation,
                        temp_msg.voice,
                        temp_msg.video_note,
                    )
                )
                if mg_id is not None:
                    original = temp_msg.caption or ""
                    cleaned = clean_text(original, header="", footer="")
                    has_btns = has_expected_buttons(
                        temp_msg.reply_markup, expected_buttons
                    )
                    if mg_id == current_group_id and current_album_head_id is not None:
                        if original.strip():
                            # Captioned secondary album item -> first-class editable candidate!
                            needs_edit, reason = evaluate_archive_needs_edit(
                                kind="album_item",
                                original_text=original,
                                cleaned_text=cleaned,
                                has_buttons=has_btns,
                                expected_buttons=expected_buttons,
                            )
                            db.upsert_archive_item(
                                channel_id=channel_id,
                                message_id=msg_id,
                                media_group_id=mg_id,
                                kind="album_item",
                                album_head_id=current_album_head_id,
                                original_text=original,
                                cleaned_text=cleaned,
                                has_expected_buttons=has_btns,
                                needs_edit=needs_edit,
                                reason=reason,
                                status="scanned",
                            )
                        else:
                            # No caption: keep album_member ONLY if Telegram explicitly rejects markup probe.
                            editable, probe_err = await _probe_markup_editable(
                                bot, channel_id, msg_id, temp_msg.reply_markup
                            )
                            if editable:
                                needs_edit, reason = evaluate_archive_needs_edit(
                                    kind="album_item",
                                    original_text="",
                                    cleaned_text="",
                                    has_buttons=has_btns,
                                    expected_buttons=expected_buttons,
                                )
                                db.upsert_archive_item(
                                    channel_id=channel_id,
                                    message_id=msg_id,
                                    media_group_id=mg_id,
                                    kind="album_item",
                                    album_head_id=current_album_head_id,
                                    original_text="",
                                    cleaned_text="",
                                    has_expected_buttons=has_btns,
                                    needs_edit=needs_edit,
                                    reason=reason,
                                    status="scanned",
                                )
                            else:
                                db.upsert_archive_item(
                                    channel_id=channel_id,
                                    message_id=msg_id,
                                    media_group_id=mg_id,
                                    kind="album_member",
                                    album_head_id=current_album_head_id,
                                    original_text="",
                                    cleaned_text="",
                                    has_expected_buttons=False,
                                    needs_edit=False,
                                    reason="album_member",
                                    status="skipped",
                                    error=probe_err,
                                )
                    else:
                        # First message of a new album -> album head.
                        current_group_id = mg_id
                        current_album_head_id = msg_id
                        needs_edit, reason = evaluate_archive_needs_edit(
                            kind="album_head",
                            original_text=original,
                            cleaned_text=cleaned,
                            has_buttons=has_btns,
                            expected_buttons=expected_buttons,
                        )
                        db.upsert_archive_item(
                            channel_id=channel_id,
                            message_id=msg_id,
                            media_group_id=mg_id,
                            kind="album_head",
                            album_head_id=msg_id,
                            original_text=original,
                            cleaned_text=cleaned,
                            has_expected_buttons=has_btns,
                            needs_edit=needs_edit,
                            reason=reason,
                            status="scanned",
                        )
                else:
                    current_group_id = None
                    current_album_head_id = None
                    if temp_msg.text is not None:
                        original = temp_msg.text
                        cleaned = clean_text(original, header="", footer="")
                        has_btns = has_expected_buttons(
                            temp_msg.reply_markup, expected_buttons
                        )
                        needs_edit, reason = evaluate_archive_needs_edit(
                            kind="text",
                            original_text=original,
                            cleaned_text=cleaned,
                            has_buttons=has_btns,
                            expected_buttons=expected_buttons,
                        )
                        db.upsert_archive_item(
                            channel_id=channel_id,
                            message_id=msg_id,
                            media_group_id=None,
                            kind="text",
                            album_head_id=None,
                            original_text=original,
                            cleaned_text=cleaned,
                            has_expected_buttons=has_btns,
                            needs_edit=needs_edit,
                            reason=reason,
                            status="scanned",
                        )
                    elif has_media and temp_msg.video_note is None:
                        original = temp_msg.caption or ""
                        cleaned = clean_text(original, header="", footer="")
                        has_btns = has_expected_buttons(
                            temp_msg.reply_markup, expected_buttons
                        )
                        needs_edit, reason = evaluate_archive_needs_edit(
                            kind="media",
                            original_text=original,
                            cleaned_text=cleaned,
                            has_buttons=has_btns,
                            expected_buttons=expected_buttons,
                        )
                        db.upsert_archive_item(
                            channel_id=channel_id,
                            message_id=msg_id,
                            media_group_id=None,
                            kind="media",
                            album_head_id=None,
                            original_text=original,
                            cleaned_text=cleaned,
                            has_expected_buttons=has_btns,
                            needs_edit=needs_edit,
                            reason=reason,
                            status="scanned",
                        )
                    else:
                        db.upsert_archive_item(
                            channel_id=channel_id,
                            message_id=msg_id,
                            media_group_id=None,
                            kind="other",
                            album_head_id=None,
                            original_text="",
                            cleaned_text="",
                            has_expected_buttons=False,
                            needs_edit=False,
                            reason="other",
                            status="skipped",
                        )
            except TelegramForbiddenError as exc:
                scan_failed += 1
                stopped_reason = format_telegram_error(exc)
                break
            finally:
                try:
                    await bot.delete_message(
                        chat_id=admin_chat_id,
                        message_id=temp_msg.message_id,
                    )
                except Exception:
                    pass

        last_scanned_id = msg_id
        if idx % ARCHIVE_CHUNK_SIZE == 0 or msg_id == end_id:
            db.upsert_archive_job(
                channel_id=channel_id,
                start_id=start_id,
                end_id=end_id,
                phase="scanning",
                last_scanned_id=last_scanned_id,
                last_applied_id=0,
            )

        if msg_id < end_id and delay_seconds > 0:
            await asyncio.sleep(delay_seconds)

        if total >= ARCHIVE_PROGRESS_INTERVAL and (idx % ARCHIVE_PROGRESS_INTERVAL == 0):
            snap = _stats_from_scan_summary(
                db.get_archive_scan_summary(channel_id, start_id, end_id),
                total=total,
                scanned=idx,
                failed=scan_failed,
            )
            try:
                await status_message.edit_text(
                    render_archive_scan_summary(
                        channel_id, start_id, end_id, snap, finished=False
                    )
                )
            except TelegramBadRequest:
                pass

    summary = db.get_archive_scan_summary(channel_id, start_id, end_id)
    final_phase = (
        "stopped"
        if stopped_reason
        else ("ready" if summary["needs_edit"] > 0 else "done")
    )
    db.upsert_archive_job(
        channel_id=channel_id,
        start_id=start_id,
        end_id=end_id,
        phase=final_phase,
        last_scanned_id=last_scanned_id,
        last_applied_id=0,
    )
    return _stats_from_scan_summary(
        summary,
        total=total,
        scanned=max(0, last_scanned_id - start_id + 1),
        failed=scan_failed,
        stopped_reason=stopped_reason,
    )


async def _run_archive_apply(
    bot: Bot,
    db: Database,
    *,
    channel_id: str,
    start_id: int,
    end_id: int,
    status_message: Message,
    delay_seconds: float = ARCHIVE_EDIT_DELAY_SECONDS,
    chunk_size: int = ARCHIVE_CHUNK_SIZE,
) -> ArchiveStats:
    """Apply edits in chunked SQLite checkpoints to pending ``needs_edit`` items."""
    expected_buttons = db.list_buttons()
    keyboard = build_inline_keyboard(expected_buttons)
    initial_summary = db.get_archive_apply_summary(channel_id, start_id, end_id)
    total_target = initial_summary["needs_edit_total"] or initial_summary["pending"]
    stopped_reason = ""
    last_applied_id = 0
    processed_this_run = 0

    existing_job = db.get_archive_job(channel_id)
    if existing_job is not None:
        last_applied_id = existing_job.last_applied_id

    db.upsert_archive_job(
        channel_id=channel_id,
        start_id=start_id,
        end_id=end_id,
        phase="applying",
        last_scanned_id=end_id,
        last_applied_id=last_applied_id,
    )

    while True:
        chunk = db.list_archive_items_needing_edit(
            channel_id,
            start_id,
            end_id,
            only_pending=True,
            after_message_id=last_applied_id,
            limit=chunk_size,
        )
        if not chunk:
            break

        for item in chunk:
            processed_this_run += 1
            try:
                await _apply_single_archive_item(
                    bot=bot,
                    db=db,
                    item=item,
                    expected_buttons=expected_buttons,
                    keyboard=keyboard,
                )
            except TelegramForbiddenError as exc:
                stopped_reason = format_telegram_error(exc)
                db.update_archive_item_status(
                    item.channel_id, item.message_id, "failed", str(exc)
                )
                logger.warning(
                    "Archive apply stopped (Forbidden) at msg_id=%s: %s",
                    item.message_id,
                    exc,
                )
                break

            last_applied_id = item.message_id

            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)

            if total_target >= ARCHIVE_PROGRESS_INTERVAL and (
                processed_this_run % ARCHIVE_PROGRESS_INTERVAL == 0
            ):
                snap = _stats_from_apply_summary(
                    db, channel_id, start_id, end_id, total=total_target
                )
                try:
                    await status_message.edit_text(
                        render_archive_summary(
                            channel_id, start_id, end_id, snap, finished=False
                        )
                    )
                except TelegramBadRequest:
                    pass

        db.upsert_archive_job(
            channel_id=channel_id,
            start_id=start_id,
            end_id=end_id,
            phase="stopped" if stopped_reason else "applying",
            last_scanned_id=end_id,
            last_applied_id=last_applied_id,
        )
        if stopped_reason:
            break

    db.upsert_archive_job(
        channel_id=channel_id,
        start_id=start_id,
        end_id=end_id,
        phase="stopped" if stopped_reason else "done",
        last_scanned_id=end_id,
        last_applied_id=last_applied_id,
    )
    return _stats_from_apply_summary(
        db,
        channel_id,
        start_id,
        end_id,
        total=total_target,
        stopped_reason=stopped_reason,
    )


async def _apply_markup_only_fallback(
    *,
    bot: Bot,
    db: Database,
    item: ArchiveItem,
    keyboard: InlineKeyboardMarkup | None,
) -> None:
    """Call ``edit_message_reply_markup`` and record the exact outcome."""
    btn_urls = _extract_keyboard_urls(keyboard)
    if keyboard is None:
        db.update_archive_item_status(
            item.channel_id, item.message_id, "unchanged", "no_buttons_configured"
        )
        return
    try:
        await _call_with_retry(
            lambda: bot.edit_message_reply_markup(
                chat_id=item.channel_id,
                message_id=item.message_id,
                reply_markup=keyboard,
            )
        )
        db.update_archive_item_status(
            item.channel_id, item.message_id, "markup_only_edited"
        )
    except TelegramForbiddenError as exc:
        _log_edit_error(
            item.channel_id,
            item.message_id,
            item.kind,
            "edit_message_reply_markup",
            btn_urls,
            str(exc),
        )
        raise
    except TelegramBadRequest as exc:
        detail = exc.message or str(exc)
        low = detail.lower()
        if _is_not_modified_error(detail):
            # Classify "message is not modified" immediately as unchanged;
            # never log it as an error or retry sending the same content.
            db.update_archive_item_status(
                item.channel_id, item.message_id, "unchanged", detail
            )
        elif _is_not_found_error(detail):
            db.update_archive_item_status(
                item.channel_id, item.message_id, "missing", detail
            )
        elif "button_url_invalid" in low:
            _log_edit_error(
                item.channel_id,
                item.message_id,
                item.kind,
                "edit_message_reply_markup",
                btn_urls,
                detail,
            )
            db.update_archive_item_status(
                item.channel_id, item.message_id, "failed", detail
            )
        else:
            _log_edit_error(
                item.channel_id,
                item.message_id,
                item.kind,
                "edit_message_reply_markup",
                btn_urls,
                detail,
            )
            db.update_archive_item_status(
                item.channel_id, item.message_id, "unsupported", detail
            )
    except TelegramNotFound as exc:
        db.update_archive_item_status(
            item.channel_id, item.message_id, "missing", str(exc)
        )


async def _apply_single_archive_item(
    *,
    bot: Bot,
    db: Database,
    item: ArchiveItem,
    expected_buttons: list[Button],
    keyboard: InlineKeyboardMarkup | None,
) -> None:
    """Apply caption/text cleaning and subscribe inline buttons to one item.

    - Uses ``edit_message_reply_markup`` ONLY when there is no real text/caption
      change (including album items whose caption is already clean), so the same
      caption/text is never re-sent needlessly.
    - Classifies ``message is not modified`` immediately as ``unchanged``.
    - Logs exact API method name, button URL(s), and Telegram error string to
      ``edit_errors.log`` on actual failures.
    """
    btn_urls = _extract_keyboard_urls(keyboard)
    needs_caption = item.cleaned_text != item.original_text
    needs_buttons = bool(expected_buttons) and (not item.has_expected_buttons)

    if not needs_caption and not needs_buttons:
        db.update_archive_item_status(
            item.channel_id, item.message_id, "unchanged", "already_clean"
        )
        return

    called_method = "edit_message_reply_markup"
    try:
        if item.kind == "text":
            if not item.cleaned_text:
                db.update_archive_item_status(
                    item.channel_id, item.message_id, "unchanged", "empty_after_clean"
                )
                return
            if not is_within_limit(item.cleaned_text, is_media=False):
                db.update_archive_item_status(
                    item.channel_id, item.message_id, "failed", "text_too_long"
                )
                return
            if needs_caption:
                called_method = "edit_message_text"
                try:
                    await _call_with_retry(
                        lambda: bot.edit_message_text(
                            chat_id=item.channel_id,
                            message_id=item.message_id,
                            text=item.cleaned_text,
                            parse_mode=None,
                            reply_markup=keyboard,
                        )
                    )
                    db.update_archive_item_status(
                        item.channel_id, item.message_id, "edited"
                    )
                    return
                except TelegramBadRequest as exc:
                    if _is_not_modified_error(exc.message or str(exc)):
                        db.update_archive_item_status(
                            item.channel_id,
                            item.message_id,
                            "unchanged",
                            exc.message or str(exc),
                        )
                        return
                    raise
            await _apply_markup_only_fallback(
                bot=bot, db=db, item=item, keyboard=keyboard
            )
            return

        if item.kind in {"media", "album_head", "album_item"}:
            if not is_within_limit(item.cleaned_text, is_media=True):
                db.update_archive_item_status(
                    item.channel_id, item.message_id, "failed", "caption_too_long"
                )
                return
            # No real caption change -> update reply_markup ONLY (never re-send
            # the same caption across media/album items).
            if not needs_caption:
                await _apply_markup_only_fallback(
                    bot=bot, db=db, item=item, keyboard=keyboard
                )
                return

            has_any_caption = bool(item.original_text or item.cleaned_text)
            if not has_any_caption:
                await _apply_markup_only_fallback(
                    bot=bot, db=db, item=item, keyboard=keyboard
                )
                return

            called_method = "edit_message_caption"
            caption_arg = item.cleaned_text or None
            try:
                await _call_with_retry(
                    lambda: bot.edit_message_caption(
                        chat_id=item.channel_id,
                        message_id=item.message_id,
                        caption=caption_arg,
                        parse_mode=None,
                        reply_markup=keyboard,
                    )
                )
                db.update_archive_item_status(
                    item.channel_id, item.message_id, "edited"
                )
                return
            except TelegramBadRequest as exc:
                detail = exc.message or str(exc)
                low = detail.lower()
                if _is_not_modified_error(detail):
                    db.update_archive_item_status(
                        item.channel_id, item.message_id, "unchanged", detail
                    )
                    return
                if "there is no caption" in low:
                    await _apply_markup_only_fallback(
                        bot=bot, db=db, item=item, keyboard=keyboard
                    )
                    return
                # For album messages where Telegram rejects inline buttons on caption edit,
                # still try cleaning the caption alone before recording unsupported.
                if (
                    item.kind in {"album_head", "album_item"}
                    and keyboard is not None
                    and "not found" not in low
                ):
                    try:
                        await _call_with_retry(
                            lambda: bot.edit_message_caption(
                                chat_id=item.channel_id,
                                message_id=item.message_id,
                                caption=caption_arg,
                                parse_mode=None,
                            )
                        )
                        _log_edit_error(
                            item.channel_id,
                            item.message_id,
                            item.kind,
                            "edit_message_caption",
                            btn_urls,
                            f"buttons_rejected_caption_cleaned: {detail}",
                        )
                        db.update_archive_item_status(
                            item.channel_id,
                            item.message_id,
                            "edited",
                            f"caption_only_buttons_unsupported: {detail}",
                        )
                        return
                    except TelegramBadRequest as fallback_exc:
                        fb_detail = fallback_exc.message or str(fallback_exc)
                        if _is_not_modified_error(fb_detail):
                            db.update_archive_item_status(
                                item.channel_id,
                                item.message_id,
                                "unchanged",
                                fb_detail,
                            )
                            return
                        _log_edit_error(
                            item.channel_id,
                            item.message_id,
                            item.kind,
                            "edit_message_caption",
                            btn_urls,
                            fb_detail,
                        )
                        db.update_archive_item_status(
                            item.channel_id,
                            item.message_id,
                            "unsupported",
                            fb_detail,
                        )
                        return
                raise

        db.update_archive_item_status(
            item.channel_id, item.message_id, "unsupported", f"non_editable_kind:{item.kind}"
        )
    except TelegramForbiddenError as exc:
        _log_edit_error(
            item.channel_id,
            item.message_id,
            item.kind,
            called_method,
            btn_urls,
            str(exc),
        )
        raise
    except TelegramBadRequest as exc:
        detail = exc.message or str(exc)
        low = detail.lower()
        if _is_not_modified_error(detail):
            db.update_archive_item_status(
                item.channel_id, item.message_id, "unchanged", detail
            )
        elif _is_not_found_error(detail):
            db.update_archive_item_status(
                item.channel_id, item.message_id, "missing", detail
            )
        elif "button_url_invalid" in low:
            _log_edit_error(
                item.channel_id,
                item.message_id,
                item.kind,
                called_method,
                btn_urls,
                detail,
            )
            db.update_archive_item_status(
                item.channel_id, item.message_id, "failed", detail
            )
        else:
            _log_edit_error(
                item.channel_id,
                item.message_id,
                item.kind,
                called_method,
                btn_urls,
                detail,
            )
            db.update_archive_item_status(
                item.channel_id, item.message_id, "unsupported", detail
            )
    except TelegramNotFound as exc:
        db.update_archive_item_status(
            item.channel_id, item.message_id, "missing", str(exc)
        )
    except Exception as exc:
        _log_edit_error(
            item.channel_id,
            item.message_id,
            item.kind,
            called_method,
            btn_urls,
            repr(exc),
        )
        logger.exception("Unexpected error applying archive msg_id=%s", item.message_id)
        db.update_archive_item_status(
            item.channel_id, item.message_id, "failed", str(exc)
        )


# ----------------------------------------------------------------------
# Router factory
# ----------------------------------------------------------------------
def create_router(
    config: Config,
    db: Database,
    bot: Bot,
    album_buffer: MediaGroupBuffer,
    pending_captions: PendingCaptionBuffer | None = None,
) -> Router:
    """Create and configure the main command, callback, and publishing router."""
    router = Router(name="channel_manager")
    active_archive_channels: set[str] = set()

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            render_help_text() + "\n\n" + render_status_text(db),
            reply_markup=build_menu_keyboard(),
        )

    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(render_help_text(), reply_markup=build_menu_keyboard())

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        current = await state.get_state()
        await state.clear()
        if current:
            await message.answer("✅ تم إلغاء العملية | Operation cancelled.")
        else:
            await message.answer("ℹ️ لا توجد عملية جارية لإلغائها | Nothing to cancel.")

    @router.callback_query(F.data.startswith("menu:"))
    async def cb_menu(callback: CallbackQuery) -> None:
        action = (callback.data or "").split(":", 1)[1]
        if action == "status":
            text, markup = render_status_text(db), build_menu_keyboard()
        elif action == "btns":
            text, markup = render_buttons_view(db)
        elif action == "posts":
            text, markup = render_posts_text(db), build_menu_keyboard()
        elif action == "template":
            text, markup = render_template_text(db), build_menu_keyboard()
        else:
            text, markup = render_help_text(), build_menu_keyboard()
        if callback.message:
            await callback.message.answer(text, reply_markup=markup)
        await callback.answer()

    @router.callback_query(F.data.startswith("delbtn:"))
    async def cb_delbtn(callback: CallbackQuery) -> None:
        raw_id = (callback.data or "").split(":", 1)[1]
        if not raw_id.isdigit():
            await callback.answer("معرف غير صالح | Invalid ID", show_alert=True)
            return
        removed = db.delete_button(int(raw_id))
        if removed:
            await callback.answer(f"🗑 تم حذف الزر #{raw_id} | Deleted")
            if callback.message:
                text, markup = render_buttons_view(db)
                try:
                    await callback.message.edit_text(text, reply_markup=markup)
                except TelegramBadRequest:
                    await callback.message.answer(text, reply_markup=markup)
        else:
            await callback.answer("الزر غير موجود | Not found", show_alert=True)

    @router.message(Command("setchannel"))
    async def cmd_setchannel(message: Message, command: CommandObject) -> None:
        raw_id = (command.args or "").strip()
        if not raw_id:
            current = db.get_channel_id() or "غير محددة | Not set"
            await message.answer(
                f"القناة الحالية | Current channel: <code>{html.escape(current)}</code>\n"
                "الاستخدام | Usage: <code>/setchannel @mychannel</code> أو "
                "<code>/setchannel -1001234567890</code>"
            )
            return
        validated = validate_channel_identifier(raw_id)
        if not validated:
            await message.answer(
                "⚠️ معرف القناة غير صالح. استخدم <code>@username</code> أو معرفاً رقمياً مثل "
                "<code>-1001234567890</code>.\n"
                "Invalid channel identifier."
            )
            return
        db.set_channel_id(validated)
        perm_report = await _check_channel_permissions(bot, validated)
        await message.answer(
            f"💾 تم تحديث القناة المستهدفة إلى <code>{html.escape(validated)}</code>.\n{perm_report}"
        )

    @router.message(Command("template"))
    async def cmd_template(message: Message, command: CommandObject) -> None:
        args = (command.args or "").strip()
        if not args or args.lower() == "show":
            await message.answer(render_template_text(db))
            return

        parts = args.split(maxsplit=1)
        subcmd = parts[0].lower()
        value = parts[1].strip() if len(parts) > 1 else ""

        if subcmd == "header":
            db.set_setting(SETTING_HEADER, value)
            await message.answer("✅ تم تحديث الترويسة | Header updated.\n\n" + render_template_text(db))
        elif subcmd == "footer":
            db.set_setting(SETTING_FOOTER, value)
            await message.answer("✅ تم تحديث التذييل | Footer updated.\n\n" + render_template_text(db))
        elif subcmd == "companion":
            if not value:
                await message.answer("⚠️ أرسل النص بعد الأمر: <code>/template companion النص</code>")
                return
            db.set_setting(SETTING_COMPANION_TEXT, value)
            await message.answer(
                "✅ تم تحديث نص رسالة الأزرار المرافقة | Companion text updated."
            )
        elif subcmd == "clear":
            target = value.lower() or "all"
            if target in {"header", "all"}:
                db.set_setting(SETTING_HEADER, "")
            if target in {"footer", "all"}:
                db.set_setting(SETTING_FOOTER, "")
            if target not in {"header", "footer", "all"}:
                await message.answer("الاستخدام: <code>/template clear header|footer|all</code>")
                return
            await message.answer("🧹 تم مسح القالب المحدد | Template cleared.")
        else:
            await message.answer(render_template_text(db))

    @router.message(Command("addbtn"))
    async def cmd_addbtn(message: Message, command: CommandObject) -> None:
        raw = (command.args or "").strip()
        if not raw or "|" not in raw:
            await message.answer(
                "⚠️ الصيغة الصحيحة | Usage:\n"
                "<code>/addbtn اسم الزر | https://t.me/channel</code>\n"
                "اختياري (ترتيب الصف) | Optional row order:\n"
                "<code>/addbtn زر 1 | https://example.com | 0</code>"
            )
            return

        fields = [part.strip() for part in raw.split("|")]
        if len(fields) not in {2, 3}:
            await message.answer(
                "⚠️ استخدم الفاصل <code>|</code> بين النص والرابط (ويمكن رقم الصف كحقل ثالث)."
            )
            return

        label, raw_url = fields[0], fields[1]
        row_order: int | None = None
        if len(fields) == 3:
            try:
                row_order = int(fields[2])
            except ValueError:
                await message.answer("⚠️ رقم الصف (row) يجب أن يكون عدداً صحيحاً.")
                return

        if not label:
            await message.answer("⚠️ نص الزر لا يمكن أن يكون فارغاً. | Button label cannot be empty.")
            return
        normalized_url = validate_button_url(raw_url)
        if normalized_url is None:
            await message.answer(
                "⚠️ الرابط غير صالح. يُقبل فقط <code>http://</code> أو <code>https://</code> "
                "أو <code>t.me/...</code>.\nInvalid URL."
            )
            return

        try:
            btn = db.add_button(label, normalized_url, row_order=row_order)
        except ValueError as exc:
            await message.answer(f"⚠️ {html.escape(str(exc))}")
            return

        await message.answer(
            f"✅ تمت إضافة الزر | Button added:\n"
            f"• <b>ID:</b> <code>{btn.id}</code> (row {btn.row_order})\n"
            f"• <b>Label:</b> {html.escape(btn.label)}\n"
            f"• <b>URL:</b> <code>{html.escape(btn.url)}</code>"
        )

    @router.message(Command("btns"))
    async def cmd_btns(message: Message) -> None:
        text, markup = render_buttons_view(db)
        await message.answer(text, reply_markup=markup)

    @router.message(Command("delbtn"))
    async def cmd_delbtn(message: Message, command: CommandObject) -> None:
        raw_id = (command.args or "").strip()
        if not raw_id.isdigit():
            await message.answer("الاستخدام | Usage: <code>/delbtn &lt;id&gt;</code>")
            return
        deleted = db.delete_button(int(raw_id))
        if deleted:
            await message.answer(f"🗑 تم حذف الزر #{raw_id} | Button deleted.")
        else:
            await message.answer(f"❓ لم يتم العثور على زر بالمعرف #{raw_id} | Button not found.")

    @router.message(Command("posts"))
    async def cmd_posts(message: Message, command: CommandObject) -> None:
        raw_limit = (command.args or "").strip()
        limit = 15
        if raw_limit:
            if not raw_limit.isdigit():
                await message.answer("الاستخدام | Usage: <code>/posts [limit]</code>")
                return
            limit = int(raw_limit)
        await message.answer(render_posts_text(db, limit=limit))

    @router.message(Command("editcaption"))
    async def cmd_editcaption(message: Message, command: CommandObject) -> None:
        raw = (command.args or "").strip()
        parts = raw.split(None, 1)
        if len(parts) < 2:
            await message.answer(
                "الاستخدام | Usage:\n<code>/editcaption &lt;key&gt; &lt;new_text&gt;</code>"
            )
            return
        post_key, new_raw_text = parts[0].strip().lower(), parts[1]
        post = db.get_post(post_key)
        if post is None:
            await message.answer(
                f"❓ لم يتم العثور على منشور بالمفتاح <code>{html.escape(post_key)}</code>."
            )
            return

        header, footer, _ = db.get_templates()
        cleaned = clean_text(new_raw_text, header=header, footer=footer)
        if not is_within_limit(cleaned, is_media=post.is_media):
            await message.answer(
                _length_error_message(is_media=post.is_media, length=len(cleaned))
            )
            return

        post_messages = db.get_post_messages(post.post_key)
        item_count = sum(1 for pm in post_messages if pm.role == "item")
        is_album = item_count > 1
        keyboard = None if is_album else build_inline_keyboard(db.list_buttons())

        try:
            if post.is_media:
                await bot.edit_message_caption(
                    chat_id=post.channel_id,
                    message_id=post.message_id,
                    caption=cleaned or None,
                    parse_mode=None,
                    reply_markup=keyboard,
                )
            else:
                if not cleaned:
                    await message.answer(
                        "⚠️ النص الجديد أصبح فارغاً بعد التنظيف. | Cleaned text cannot be empty."
                    )
                    return
                await bot.edit_message_text(
                    chat_id=post.channel_id,
                    message_id=post.message_id,
                    text=cleaned,
                    parse_mode=None,
                    reply_markup=keyboard,
                )
        except Exception as exc:
            await message.answer(format_telegram_error(exc))
            return

        db.update_post_caption(post.post_key, cleaned)
        await message.answer(
            f"✅ تم تحديث المنشور <code>{html.escape(post.post_key)}</code> | Updated successfully."
        )

    @router.message(Command("refreshbtns"))
    async def cmd_refreshbtns(message: Message, command: CommandObject) -> None:
        post_key = (command.args or "").strip().lower()
        if not post_key:
            await message.answer("الاستخدام | Usage: <code>/refreshbtns &lt;key&gt;</code>")
            return
        post = db.get_post(post_key)
        if post is None:
            await message.answer(
                f"❓ لم يتم العثور على منشور بالمفتاح <code>{html.escape(post_key)}</code>."
            )
            return

        post_messages = db.get_post_messages(post.post_key)
        companion_msg = next((pm for pm in post_messages if pm.role == "companion"), None)
        item_count = sum(1 for pm in post_messages if pm.role == "item")

        target_message_id: int
        if companion_msg is not None:
            target_message_id = companion_msg.message_id
        elif item_count > 1:
            await message.answer(
                "⚠️ هذا المنشور عبارة عن ألبوم (Media Group) بدون رسالة أزرار مرافقة.\n"
                "لا يدعم Telegram Bot API إضافة أزرار مباشرة على عناصر الألبوم. "
                "أعد نشر الألبوم بعد إضافة الأزرار لإنشاء رسالة مرافقة."
            )
            return
        else:
            target_message_id = post.message_id

        keyboard = build_inline_keyboard(db.list_buttons())
        try:
            await bot.edit_message_reply_markup(
                chat_id=post.channel_id,
                message_id=target_message_id,
                reply_markup=keyboard,
            )
        except Exception as exc:
            await message.answer(format_telegram_error(exc))
            return

        status_txt = (
            "تم تحديث الأزرار | Buttons refreshed"
            if keyboard is not None
            else "تمت إزالة الأزرار (لا توجد أزرار حالياً) | Buttons cleared"
        )
        await message.answer(
            f"✅ {status_txt} للمنشور <code>{html.escape(post.post_key)}</code> "
            f"(msg <code>{target_message_id}</code>)."
        )

    @router.message(Command("delpost"))
    async def cmd_delpost(message: Message, command: CommandObject) -> None:
        post_key = (command.args or "").strip().lower()
        if not post_key:
            await message.answer("الاستخدام | Usage: <code>/delpost &lt;key&gt;</code>")
            return
        post = db.get_post(post_key)
        if post is None:
            await message.answer(
                f"❓ لم يتم العثور على منشور بالمفتاح <code>{html.escape(post_key)}</code>."
            )
            return

        post_messages = db.get_post_messages(post.post_key)
        msg_ids = [pm.message_id for pm in post_messages] or [post.message_id]

        deleted_count = 0
        already_gone_count = 0
        fatal_error: Exception | None = None

        for msg_id in msg_ids:
            try:
                await bot.delete_message(chat_id=post.channel_id, message_id=msg_id)
                deleted_count += 1
            except TelegramBadRequest as exc:
                if "message to delete not found" in (exc.message or "").lower():
                    already_gone_count += 1
                else:
                    fatal_error = exc
            except TelegramNotFound:
                already_gone_count += 1
            except Exception as exc:
                fatal_error = exc
                break

        if fatal_error is not None and deleted_count == 0 and already_gone_count == 0:
            await message.answer(format_telegram_error(fatal_error))
            return

        db.delete_post(post.post_key)
        if fatal_error is not None:
            await message.answer(
                f"⚠️ تم حذف المنشور من قاعدة البيانات بعد حذف جزئي "
                f"({deleted_count}/{len(msg_ids)}):\n{format_telegram_error(fatal_error)}"
            )
            return

        note = (
            f" ({already_gone_count} محذوفة مسبقاً)" if already_gone_count else ""
        )
        await message.answer(
            f"🗑 تم حذف المنشور <code>{html.escape(post.post_key)}</code> "
            f"({deleted_count} رسائل من القناة){note} ومن قاعدة البيانات."
        )

    @router.message(Command("scanarchive", "editarchive"))
    async def cmd_scanarchive(message: Message, state: FSMContext) -> None:
        channel_id = db.get_channel_id()
        if not channel_id:
            await message.answer(
                "⚠️ لم يتم تحديد القناة المستهدفة بعد. استخدم <code>/setchannel &lt;id&gt;</code>.\n"
                "No target channel set yet. Use <code>/setchannel &lt;id&gt;</code>."
            )
            return
        if channel_id in active_archive_channels:
            await message.answer(
                "⏳ هناك عملية فحص/تعديل أرشيف جارية حالياً لهذه القناة. "
                "انتظر حتى تنتهي."
            )
            return
        await state.clear()
        job = db.get_archive_job(channel_id)
        if job is not None and job.phase in {"scanning", "ready", "applying", "stopped"}:
            apply_sum = db.get_archive_apply_summary(
                channel_id, job.start_id, job.end_id
            )
            await state.update_data(channel_id=channel_id)
            await message.answer(
                "<b>💾 توجد مهمة أرشيف محفوظة غير مكتملة | Saved Checkpoint Found</b>\n\n"
                f"• <b>القناة | Channel:</b> <code>{html.escape(channel_id)}</code>\n"
                f"• <b>النطاق | Range:</b> <code>{job.start_id}</code> → <code>{job.end_id}</code>\n"
                f"• <b>المرحلة | Phase:</b> <code>{html.escape(job.phase)}</code>\n"
                f"• <b>آخر فحص | Last scanned ID:</b> <code>{job.last_scanned_id}</code>\n"
                f"• <b>آخر تعديل | Last applied ID:</b> <code>{job.last_applied_id}</code>\n"
                f"• <b>عناصر متبقية للتعديل | Pending:</b> <code>{apply_sum['pending']}</code>\n\n"
                "هل تريد الاستكمال من نقطة التوقف أم بدء فحص جديد؟",
                reply_markup=build_archive_resume_keyboard(),
            )
            return

        await state.set_state(EditArchiveStates.waiting_start)
        await state.update_data(channel_id=channel_id)
        await message.answer(
            "<b>🔎 فحص أرشيف القناة | Archive Scan (1/2)</b>\n\n"
            f"• <b>القناة المستهدفة | Channel:</b> <code>{html.escape(channel_id)}</code>\n\n"
            "أرسل <b>رقم أول رسالة</b> (<code>start_msg</code>) أو رابطها:\n"
            "مثال: <code>120</code> أو <code>https://t.me/channel/120</code>\n\n"
            "<i>أرسل /cancel للإلغاء في أي وقت.</i>",
            reply_markup=build_archive_cancel_keyboard(),
        )

    @router.callback_query(F.data == "archive:new")
    async def cb_archive_new(callback: CallbackQuery, state: FSMContext) -> None:
        channel_id = db.get_channel_id()
        if not channel_id:
            await callback.answer("حدد القناة أولاً | Set channel first", show_alert=True)
            return
        db.delete_archive_job(channel_id)
        await state.clear()
        await state.set_state(EditArchiveStates.waiting_start)
        await state.update_data(channel_id=channel_id)
        await callback.answer("فحص جديد | New scan")
        if callback.message:
            await callback.message.answer(
                "<b>🔎 فحص أرشيف جديد | New Archive Scan (1/2)</b>\n\n"
                f"• <b>القناة المستهدفة | Channel:</b> <code>{html.escape(channel_id)}</code>\n\n"
                "أرسل <b>رقم أول رسالة</b> (<code>start_msg</code>) أو رابطها:\n"
                "مثال: <code>120</code> أو <code>https://t.me/channel/120</code>",
                reply_markup=build_archive_cancel_keyboard(),
            )

    @router.callback_query(F.data == "archive:resume")
    async def cb_archive_resume(callback: CallbackQuery, state: FSMContext) -> None:
        channel_id = db.get_channel_id()
        if not channel_id:
            await callback.answer("حدد القناة أولاً | Set channel first", show_alert=True)
            return
        if channel_id in active_archive_channels:
            await callback.answer("العملية جارية بالفعل | Already running", show_alert=True)
            return
        job = db.get_archive_job(channel_id)
        if job is None or callback.message is None:
            await callback.answer("لا توجد مهمة محفوظة | No checkpoint", show_alert=True)
            return

        await state.clear()
        await callback.answer("▶️ جارٍ الاستكمال | Resuming")
        active_archive_channels.add(channel_id)
        try:
            if job.last_scanned_id < job.end_id:
                snap = _stats_from_scan_summary(
                    db.get_archive_scan_summary(channel_id, job.start_id, job.end_id),
                    total=job.end_id - job.start_id + 1,
                    scanned=max(0, job.last_scanned_id - job.start_id + 1),
                )
                await callback.message.edit_text(
                    render_archive_scan_summary(
                        channel_id, job.start_id, job.end_id, snap, finished=False
                    )
                )
                scan_stats = await _run_archive_scan(
                    bot,
                    db,
                    admin_chat_id=callback.message.chat.id,
                    channel_id=channel_id,
                    start_id=job.start_id,
                    end_id=job.end_id,
                    status_message=callback.message,
                    delay_seconds=ARCHIVE_SCAN_DELAY_SECONDS,
                    resume_from_id=job.last_scanned_id,
                )
                summary_text = render_archive_scan_summary(
                    channel_id, job.start_id, job.end_id, scan_stats, finished=True
                )
                if scan_stats.needs_edit > 0 and not scan_stats.stopped_reason:
                    await state.set_state(EditArchiveStates.confirm)
                    await state.update_data(
                        channel_id=channel_id,
                        start_id=job.start_id,
                        end_id=job.end_id,
                    )
                    markup: InlineKeyboardMarkup | None = build_archive_confirm_keyboard()
                else:
                    markup = None
                try:
                    await callback.message.edit_text(summary_text, reply_markup=markup)
                except TelegramBadRequest:
                    await callback.message.answer(summary_text, reply_markup=markup)
            else:
                apply_sum = db.get_archive_apply_summary(
                    channel_id, job.start_id, job.end_id
                )
                if apply_sum["pending"] == 0:
                    db.upsert_archive_job(
                        channel_id=channel_id,
                        start_id=job.start_id,
                        end_id=job.end_id,
                        phase="done",
                        last_scanned_id=job.end_id,
                        last_applied_id=job.last_applied_id,
                    )
                    await callback.message.edit_text(
                        render_archive_summary(
                            channel_id,
                            job.start_id,
                            job.end_id,
                            _stats_from_apply_summary(
                                db,
                                channel_id,
                                job.start_id,
                                job.end_id,
                                total=apply_sum["needs_edit_total"],
                            ),
                            finished=True,
                        )
                    )
                    return

                snap_apply = _stats_from_apply_summary(
                    db,
                    channel_id,
                    job.start_id,
                    job.end_id,
                    total=apply_sum["needs_edit_total"],
                )
                await callback.message.edit_text(
                    render_archive_summary(
                        channel_id, job.start_id, job.end_id, snap_apply, finished=False
                    )
                )
                stats = await _run_archive_apply(
                    bot,
                    db,
                    channel_id=channel_id,
                    start_id=job.start_id,
                    end_id=job.end_id,
                    status_message=callback.message,
                    delay_seconds=ARCHIVE_EDIT_DELAY_SECONDS,
                )
                final_text = render_archive_summary(
                    channel_id, job.start_id, job.end_id, stats, finished=True
                )
                try:
                    await callback.message.edit_text(final_text)
                except TelegramBadRequest:
                    await callback.message.answer(final_text)
        finally:
            active_archive_channels.discard(channel_id)

    @router.message(EditArchiveStates.waiting_start, F.text, ~F.text.startswith("/"))
    async def archive_got_start(message: Message, state: FSMContext) -> None:
        start_id = parse_message_id(message.text or "")
        if start_id is None:
            await message.answer(
                "⚠️ صيغة غير صالحة. أرسل رقماً موجباً أو رابط <code>t.me/.../&lt;id&gt;</code>.\n"
                "Invalid message ID or link.",
                reply_markup=build_archive_cancel_keyboard(),
            )
            return
        await state.update_data(start_id=start_id)
        await state.set_state(EditArchiveStates.waiting_end)
        await message.answer(
            f"✅ <b>start_msg:</b> <code>{start_id}</code>\n\n"
            "<b>الخطوة (2/2):</b> أرسل <b>رقم آخر رسالة</b> (<code>end_msg</code>) أو رابطها:\n"
            "مثال: <code>150</code> أو <code>https://t.me/channel/150</code>",
            reply_markup=build_archive_cancel_keyboard(),
        )

    @router.message(EditArchiveStates.waiting_end, F.text, ~F.text.startswith("/"))
    async def archive_got_end(message: Message, state: FSMContext) -> None:
        end_id = parse_message_id(message.text or "")
        if end_id is None:
            await message.answer(
                "⚠️ صيغة غير صالحة. أرسل رقماً موجباً أو رابط <code>t.me/.../&lt;id&gt;</code>.\n"
                "Invalid message ID or link.",
                reply_markup=build_archive_cancel_keyboard(),
            )
            return
        data = await state.get_data()
        start_id = int(data["start_id"])
        channel_id = str(data["channel_id"])
        if start_id > end_id:
            await message.answer(
                f"⚠️ يجب أن يكون <code>start_msg</code> ({start_id}) أصغر من أو يساوي "
                f"<code>end_msg</code> ({end_id}). أعد إرسال <code>end_msg</code>.\n"
                "Invalid range: start_id must be <= end_id.",
                reply_markup=build_archive_cancel_keyboard(),
            )
            return

        total = end_id - start_id + 1
        if total > ARCHIVE_MAX_RANGE:
            await message.answer(
                f"⚠️ النطاق كبير جداً ({total} رسالة). الحد الأقصى للدفعة الواحدة هو "
                f"<code>{ARCHIVE_MAX_RANGE}</code> رسالة لتجنب FloodWait.\n"
                "قسّم النطاق إلى دفعات أصغر وأعد إرسال <code>end_msg</code>.",
                reply_markup=build_archive_cancel_keyboard(),
            )
            return
        if channel_id in active_archive_channels:
            await message.answer("⏳ هناك عملية جارية حالياً لهذه القناة. انتظر حتى تنتهي.")
            return

        initial_scan = ArchiveScanStats(total=total)
        status_msg = await message.answer(
            render_archive_scan_summary(
                channel_id, start_id, end_id, initial_scan, finished=False
            )
        )
        active_archive_channels.add(channel_id)
        try:
            scan_stats = await _run_archive_scan(
                bot,
                db,
                admin_chat_id=message.chat.id,
                channel_id=channel_id,
                start_id=start_id,
                end_id=end_id,
                status_message=status_msg,
                delay_seconds=ARCHIVE_SCAN_DELAY_SECONDS,
            )
        finally:
            active_archive_channels.discard(channel_id)

        summary_text = render_archive_scan_summary(
            channel_id, start_id, end_id, scan_stats, finished=True
        )
        if scan_stats.needs_edit > 0 and not scan_stats.stopped_reason:
            await state.update_data(end_id=end_id)
            await state.set_state(EditArchiveStates.confirm)
            markup: InlineKeyboardMarkup | None = build_archive_confirm_keyboard()
        else:
            await state.clear()
            markup = None

        try:
            await status_msg.edit_text(summary_text, reply_markup=markup)
        except TelegramBadRequest:
            await message.answer(summary_text, reply_markup=markup)

    @router.message(
        StateFilter(EditArchiveStates.waiting_start, EditArchiveStates.waiting_end)
    )
    async def archive_unexpected_input(message: Message) -> None:
        await message.answer(
            "⚠️ أرسل رقم الرسالة أو رابط <code>t.me/.../&lt;id&gt;</code> نصاً، أو /cancel للإلغاء.",
            reply_markup=build_archive_cancel_keyboard(),
        )

    @router.callback_query(F.data == "archive:cancel")
    async def cb_archive_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.answer("تم الإلغاء | Cancelled")
        if callback.message:
            try:
                await callback.message.edit_text(
                    "❌ تم إلغاء عملية فحص/تعديل الأرشيف | Archive operation cancelled."
                )
            except TelegramBadRequest:
                await callback.message.answer(
                    "❌ تم إلغاء عملية فحص/تعديل الأرشيف | Archive operation cancelled."
                )

    @router.callback_query(EditArchiveStates.confirm, F.data == "archive:confirm")
    async def cb_archive_confirm(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        await state.clear()
        channel_id = str(data.get("channel_id", ""))
        start_id = int(data.get("start_id", 0))
        end_id = int(data.get("end_id", 0))
        if not channel_id or start_id <= 0 or end_id < start_id:
            await callback.answer("بيانات غير صالحة | Invalid state", show_alert=True)
            return
        if channel_id in active_archive_channels:
            await callback.answer("العملية جارية بالفعل | Already running", show_alert=True)
            return
        if callback.message is None:
            await callback.answer("خطأ | Error", show_alert=True)
            return

        pending = db.list_archive_items_needing_edit(
            channel_id, start_id, end_id, only_pending=True
        )
        if not pending:
            await callback.answer("لا توجد عناصر للتعديل | Nothing to edit", show_alert=True)
            await callback.message.edit_text("✨ لا توجد عناصر <code>needs_edit</code> متبقية للتعديل.")
            return

        await callback.answer("🚀 بدأ التعديل | Started")
        active_archive_channels.add(channel_id)
        initial_stats = _stats_from_apply_summary(
            db, channel_id, start_id, end_id, total=len(pending)
        )
        try:
            await callback.message.edit_text(
                render_archive_summary(
                    channel_id, start_id, end_id, initial_stats, finished=False
                )
            )
            stats = await _run_archive_apply(
                bot,
                db,
                channel_id=channel_id,
                start_id=start_id,
                end_id=end_id,
                status_message=callback.message,
                delay_seconds=ARCHIVE_EDIT_DELAY_SECONDS,
            )
        finally:
            active_archive_channels.discard(channel_id)

        final_text = render_archive_summary(
            channel_id, start_id, end_id, stats, finished=True
        )
        try:
            await callback.message.edit_text(final_text)
        except TelegramBadRequest:
            await callback.message.answer(final_text)

    @router.callback_query(F.data == "archive:confirm")
    async def cb_archive_confirm_expired(callback: CallbackQuery) -> None:
        await callback.answer(
            "انتهت الجلسة، أرسل /scanarchive من جديد | Session expired",
            show_alert=True,
        )

    @router.message(EditArchiveStates.confirm)
    async def archive_confirm_hint(message: Message) -> None:
        await message.answer(
            "اضغط زر <b>✅ بدء التعديل</b> أو <b>❌ إلغاء</b> بالأعلى، أو أرسل /cancel.",
            reply_markup=build_archive_cancel_keyboard(),
        )

    @router.message(Command("addsubrange"))
    async def cmd_addsubrange(message: Message, command: CommandObject) -> None:
        channel_id = db.get_channel_id()
        if not channel_id:
            await message.answer(
                "⚠️ لم يتم تحديد القناة المستهدفة بعد. استخدم <code>/setchannel &lt;id&gt;</code>."
            )
            return
        if channel_id in active_archive_channels:
            await message.answer(
                "⏳ هناك عملية أرشيف جارية حالياً لهذه القناة. انتظر حتى تنتهي."
            )
            return

        raw = (command.args or "").strip()
        if not raw:
            await message.answer(
                "<b>الاستخدام | Usage:</b>\n"
                "• اختبار رسالة واحدة:\n"
                "<code>/addsubrange 77 77</code>\n"
                "• مع تأخير مخصص:\n"
                "<code>/addsubrange 77 150 0.8</code>\n"
                "• مع رابط ونص مخصص:\n"
                "<code>/addsubrange 77 150 0.8 https://t.me/channel | اشترك في القناة</code>"
            )
            return

        # Optional inline override separated by '|' for custom label.
        custom_label: str | None = None
        if "|" in raw:
            left_part, label_part = raw.split("|", 1)
            raw = left_part.strip()
            custom_label = label_part.strip() or None

        tokens = raw.split()
        if len(tokens) < 2:
            await message.answer(
                "⚠️ أرسل رقم البداية والنهاية:\n<code>/addsubrange 77 77</code>"
            )
            return

        start_id = parse_message_id(tokens[0])
        end_id = parse_message_id(tokens[1])
        if start_id is None or end_id is None:
            await message.answer(
                "⚠️ معرّف البداية أو النهاية غير صالح. أرسل رقماً موجباً أو رابط <code>t.me/.../&lt;id&gt;</code>."
            )
            return
        if start_id > end_id:
            await message.answer(
                f"⚠️ يجب أن يكون <code>start_id</code> ({start_id}) أصغر من أو يساوي <code>end_id</code> ({end_id})."
            )
            return

        delay = SUB_DEFAULT_DELAY_SECONDS
        custom_url: str | None = None
        if len(tokens) >= 3:
            if tokens[2].startswith("https://") or tokens[2].startswith("http://"):
                custom_url = tokens[2]
            else:
                try:
                    delay = float(tokens[2])
                    if delay < 0:
                        raise ValueError("negative delay")
                except ValueError:
                    await message.answer(
                        "⚠️ قيمة التأخير (delay) يجب أن تكون رقماً غير سالب مثل <code>0.8</code>."
                    )
                    return
        if len(tokens) >= 4:
            custom_url = tokens[3]

        # Resolve subscribe button URL & label (explicit -> DB first valid -> config default).
        sub_url = custom_url or ""
        sub_label = custom_label or ""
        if not sub_url:
            for btn in db.list_buttons():
                if validate_subscribe_url(btn.url):
                    sub_url = btn.url
                    sub_label = sub_label or btn.label
                    break
        if not sub_url and config.default_sub_url:
            sub_url = config.default_sub_url
            sub_label = sub_label or config.default_sub_text
        sub_label = sub_label or DEFAULT_SUBSCRIBE_LABEL

        validated_url = validate_subscribe_url(sub_url)
        if validated_url is None:
            await message.answer(
                "⚠️ رابط الاشتراك غير صالح: يجب أن يبدأ بـ <code>https://t.me/</code>.\n"
                "مثال: <code>/addsubrange 77 77 0.8 https://t.me/your_channel | اشترك في القناة</code>"
            )
            return

        initial = SubscribeRangeStats(total=end_id - start_id + 1)
        status_msg = await message.answer(
            render_subscribe_range_summary(
                channel_id=channel_id,
                start_id=start_id,
                end_id=end_id,
                subscribe_url=validated_url,
                stats=initial,
                finished=False,
            )
        )
        active_archive_channels.add(channel_id)
        try:
            stats = await apply_subscribe_button_range(
                bot=bot,
                admin_chat_id=message.chat.id,
                channel_id=channel_id,
                start_id=start_id,
                end_id=end_id,
                subscribe_label=sub_label,
                subscribe_url=validated_url,
                status_message=status_msg,
                delay_seconds=delay,
            )
        finally:
            active_archive_channels.discard(channel_id)

        final_text = render_subscribe_range_summary(
            channel_id=channel_id,
            start_id=start_id,
            end_id=end_id,
            subscribe_url=validated_url,
            stats=stats,
            finished=True,
        )
        try:
            await status_msg.edit_text(final_text)
        except TelegramBadRequest:
            await message.answer(final_text)

    # Media groups MUST be matched before single-media / text handlers.
    @router.message(StateFilter(None), F.chat.type == ChatType.PRIVATE, F.media_group_id)
    async def handle_media_group(message: Message) -> None:
        await album_buffer.add(message)

    @router.message(
        StateFilter(None),
        F.chat.type == ChatType.PRIVATE,
        F.photo | F.video | F.document | F.audio,
    )
    async def handle_single_media(message: Message) -> None:
        await _publish_single_message(
            bot,
            db,
            message,
            config=config,
            pending_captions=pending_captions,
        )

    @router.message(
        StateFilter(None),
        F.chat.type == ChatType.PRIVATE,
        F.text,
        ~F.text.startswith("/"),
    )
    async def handle_single_text(message: Message) -> None:
        await _publish_single_message(
            bot,
            db,
            message,
            config=config,
            pending_captions=pending_captions,
        )

    @router.message(F.chat.type == ChatType.PRIVATE, F.text.startswith("/"))
    async def handle_unknown_command(message: Message) -> None:
        await message.answer(
            "❓ أمر غير معروف. استخدم <code>/help</code> لعرض الأوامر المتاحة.\n"
            "Unknown command. Send <code>/help</code> to see available commands."
        )

    return router


async def start_health_server(port: int) -> web.AppRunner:
    """Start a minimal HTTP server responding ``OK`` on ``/`` for Koyeb health checks."""
    async def _health_handler(_request: web.Request) -> web.Response:
        return web.Response(text="OK", status=200)

    app = web.Application()
    app.router.add_get("/", _health_handler)
    app.router.add_get("/health", _health_handler)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=int(port))
    await site.start()
    logger.info("Health check server listening on http://0.0.0.0:%d/", int(port))
    return runner


async def main() -> None:
    """Initialize config, database, health check server, bot, and start polling."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
    config = load_config()
    config.validate_for_run()

    db = Database(config.db_path)
    db.init_db(
        default_channel_id=config.default_channel_id,
        default_sub_text=config.default_sub_text,
        default_sub_url=config.default_sub_url,
        default_header=config.default_header,
        default_footer=config.default_footer,
        default_companion_text=config.media_group_companion_text,
    )

    session = AiohttpSession(timeout=BOT_REQUEST_TIMEOUT_SECONDS)
    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    guard = AdminGuardMiddleware(config)
    dp.message.middleware(guard)
    dp.callback_query.middleware(guard)

    pending_captions = PendingCaptionBuffer(
        ttl_seconds=PENDING_CAPTION_TTL_SECONDS,
        on_expire=lambda entry: _publish_standalone_text(
            bot, db, entry.origin_message, entry.cleaned_text, config=config
        ),
    )
    album_buffer = MediaGroupBuffer(
        debounce_seconds=config.media_group_debounce_seconds,
        on_flush=lambda msgs: _publish_media_group(
            bot,
            db,
            msgs,
            config=config,
            pending_captions=pending_captions,
        ),
    )
    dp.include_router(create_router(config, db, bot, album_buffer, pending_captions))

    # Start lightweight HTTP health check server for Koyeb (reads PORT env var).
    health_port = int(os.getenv("PORT", str(config.port)))
    health_runner = await start_health_server(health_port)

    # Register graceful shutdown handlers for SIGTERM/SIGINT (container restarts).
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        logger.info("Received %s, initiating graceful shutdown...", sig_name)
        asyncio.create_task(dp.stop_polling())

    signals_registered = False
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
            signals_registered = True
        except (NotImplementedError, RuntimeError):
            # Windows event loops do not support add_signal_handler.
            pass

    logger.info(
        "Starting Telegram Channel Manager bot (admins=%d, default_channel=%s, db=%s, port=%d)",
        len(config.admin_ids),
        db.get_channel_id() or "<unset>",
        config.db_path,
        health_port,
    )
    try:
        await dp.start_polling(bot, handle_signals=not signals_registered)
    finally:
        await pending_captions.cancel_all()
        await album_buffer.cancel_all()
        await health_runner.cleanup()
        await bot.session.close()
        db.close()
        logger.info("Bot shutdown complete.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
