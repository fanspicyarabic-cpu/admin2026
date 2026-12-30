"""Text cleaning, template formatting, and URL/length validation helpers.

Strips HTTP/HTTPS URLs, Telegram links (``t.me/...``, ``telegram.me/...``), and
``@mentions``, normalizes whitespace and blank lines, and optionally wraps the
result with configurable header/footer templates.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

MAX_TEXT_LENGTH = 4096
MAX_CAPTION_LENGTH = 1024

# Matches http:// or https:// URLs, plus bare t.me / telegram.me links.
_URL_PATTERN = re.compile(
    r"(?i)"
    r"(?:"
    r"https?://[^\s<>\"']+"
    r"|"
    r"(?<![A-Za-z0-9._%+-])(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>\"']+"
    r")"
)

# Matches Telegram @mentions while avoiding the domain part of email addresses.
_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_]+")

# Trailing punctuation that commonly hugs a removed URL at the end of a sentence.
_HORIZONTAL_WS_PATTERN = re.compile(r"[ \t\f\v]+")
_EXCESS_NEWLINES_PATTERN = re.compile(r"\n{3,}")

# Bare Telegram link pattern accepted by /addbtn and normalized to https://.
_BARE_TG_LINK_PATTERN = re.compile(
    r"(?i)^(?:www\.)?(?:t\.me|telegram\.me)/.+"
)


def normalize_whitespace(text: str) -> str:
    """Normalize line endings, collapse horizontal spaces, and trim blank lines."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines = [
        _HORIZONTAL_WS_PATTERN.sub(" ", line).strip()
        for line in normalized.split("\n")
    ]
    joined = "\n".join(cleaned_lines)
    joined = _EXCESS_NEWLINES_PATTERN.sub("\n\n", joined)
    return joined.strip()


def apply_template(text: str, *, header: str = "", footer: str = "") -> str:
    """Wrap ``text`` with optional ``header`` and ``footer`` blocks."""
    parts = [part.strip() for part in (header, text, footer) if part and part.strip()]
    return "\n\n".join(parts)


def clean_text(
    text: str | None,
    *,
    header: str = "",
    footer: str = "",
) -> str:
    """Remove URLs and ``@mentions``, normalize spacing, and apply templates.

    Args:
        text: Raw message text or caption (``None`` is treated as empty).
        header: Optional header prepended when non-empty.
        footer: Optional footer appended when non-empty.

    Returns:
        Cleaned, normalized text ready for publishing to Telegram.
    """
    raw = text or ""
    without_urls = _URL_PATTERN.sub("", raw)
    without_mentions = _MENTION_PATTERN.sub("", without_urls)
    body = normalize_whitespace(without_mentions)
    return apply_template(body, header=header, footer=footer)


def validate_button_url(raw_url: str) -> str | None:
    """Validate and normalize an inline keyboard button URL.

    Accepts ``http://``, ``https://``, or ``t.me/...`` / ``telegram.me/...``.
    Bare Telegram links are normalized to ``https://`` because Telegram's Bot
    API requires an explicit scheme for inline URL buttons.

    Returns:
        The normalized URL string if valid, otherwise ``None``.
    """
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return None

    if _BARE_TG_LINK_PATTERN.match(candidate):
        candidate = f"https://{candidate}"

    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if not parsed.netloc or "." not in parsed.netloc:
        return None
    return candidate


def max_length_for(*, is_media: bool) -> int:
    """Return the Telegram Bot API character limit for a text or media post."""
    return MAX_CAPTION_LENGTH if is_media else MAX_TEXT_LENGTH


def is_within_limit(text: str, *, is_media: bool) -> bool:
    """Return True if ``text`` fits within Telegram's character limit."""
    return len(text) <= max_length_for(is_media=is_media)


def truncate_snippet(text: str, max_len: int = 60) -> str:
    """Format a single-line preview snippet for ``/posts`` output."""
    single_line = " ".join(text.split())
    if not single_line:
        return "(بدون نص | empty)"
    if len(single_line) <= max_len:
        return single_line
    return f"{single_line[: max_len - 1].rstrip()}…"
