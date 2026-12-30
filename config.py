"""Environment configuration loader for the Telegram Channel Manager bot.

Reads values from environment variables (loading a local ``.env`` file via
``python-dotenv`` when present) and exposes a validated, immutable ``Config``
object with safe defaults for local testing and smoke checks.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from dotenv import load_dotenv

DEFAULT_SUB_TEXT = "اشترك في القناة | Subscribe"
DEFAULT_STORE_LABEL = "فتح المتجر"
DEFAULT_STORE_URL = "https://t.me/fanspic_bot/vip"
DEFAULT_DB_PATH = "channel_bot.db"
DEFAULT_DEBOUNCE_SECONDS = 1.2
DEFAULT_COMPANION_TEXT = "روابط مهمة | Quick Links"
DEFAULT_PORT = 8000


def _parse_port(raw: str, default: int = DEFAULT_PORT) -> int:
    """Parse TCP port for the Koyeb health check server."""
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        port = int(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid PORT value {raw!r}: expected an integer.") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid PORT value {port}: must be between 1 and 65535.")
    return port


def _parse_admin_ids(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of numeric Telegram user IDs.

    Empty entries are ignored. Non-integer values raise ``ValueError`` so
    misconfigurations fail loudly instead of silently granting or dropping
    admin access.
    """
    ids: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            user_id = int(item)
        except ValueError as exc:
            raise ValueError(
                f"Invalid ADMIN_IDS entry {item!r}: expected comma-separated integers."
            ) from exc
        if user_id not in seen:
            seen.add(user_id)
            ids.append(user_id)
    return tuple(ids)


def _parse_float(raw: str, default: float, name: str) -> float:
    """Parse a positive float environment setting with a safe fallback."""
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid {name} value {raw!r}: expected a number.") from exc
    if value <= 0:
        raise ValueError(f"Invalid {name} value {value}: must be greater than 0.")
    return value


@dataclass(frozen=True)
class Config:
    """Immutable runtime configuration for the bot."""

    bot_token: str = ""
    admin_ids: tuple[int, ...] = ()
    default_channel_id: str = ""
    default_sub_text: str = DEFAULT_SUB_TEXT
    default_sub_url: str = ""
    store_button_label: str = DEFAULT_STORE_LABEL
    store_button_url: str = DEFAULT_STORE_URL
    db_path: str = DEFAULT_DB_PATH
    default_header: str = ""
    default_footer: str = ""
    media_group_debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS
    media_group_companion_text: str = DEFAULT_COMPANION_TEXT
    port: int = DEFAULT_PORT

    def is_admin(self, user_id: int | None) -> bool:
        """Return True if ``user_id`` is explicitly listed in ``admin_ids``."""
        return user_id is not None and user_id in self.admin_ids

    def validate_for_run(self) -> None:
        """Validate required secrets before starting Telegram polling."""
        token = self.bot_token.strip()
        if not token or token == "YOUR_BOT_TOKEN_HERE":
            raise RuntimeError(
                "BOT_TOKEN is missing or still set to a placeholder. "
                "Set a valid token in your .env file or environment."
            )
        if not self.admin_ids:
            raise RuntimeError(
                "ADMIN_IDS is empty. Set at least one numeric Telegram user ID "
                "in your .env file or environment before starting the bot."
            )


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    load_env_file: bool = True,
) -> Config:
    """Load and parse bot settings from ``env`` (or ``os.environ``).

    Args:
        env: Optional mapping to read variables from (useful for tests).
        load_env_file: When True and ``env`` is None, load ``.env`` first.

    Returns:
        A populated ``Config`` instance.
    """
    if env is None:
        if load_env_file:
            load_dotenv()
        source: Mapping[str, str] = os.environ
    else:
        source = env

    channel_id = (
        source.get("TARGET_CHANNEL_ID", "").strip()
        or source.get("DEFAULT_CHANNEL_ID", "").strip()
    )
    return Config(
        bot_token=source.get("BOT_TOKEN", "").strip(),
        admin_ids=_parse_admin_ids(source.get("ADMIN_IDS", "")),
        default_channel_id=channel_id,
        default_sub_text=source.get("DEFAULT_SUB_TEXT", DEFAULT_SUB_TEXT).strip(),
        default_sub_url=source.get("DEFAULT_SUB_URL", "").strip(),
        store_button_label=(
            source.get("STORE_BUTTON_LABEL", DEFAULT_STORE_LABEL).strip()
            or DEFAULT_STORE_LABEL
        ),
        store_button_url=(
            source.get("STORE_BUTTON_URL", DEFAULT_STORE_URL).strip()
            or DEFAULT_STORE_URL
        ),
        db_path=source.get("DB_PATH", DEFAULT_DB_PATH).strip() or DEFAULT_DB_PATH,
        default_header=source.get("DEFAULT_HEADER", "").strip(),
        default_footer=source.get("DEFAULT_FOOTER", "").strip(),
        media_group_debounce_seconds=_parse_float(
            source.get("MEDIA_GROUP_DEBOUNCE_SECONDS", ""),
            DEFAULT_DEBOUNCE_SECONDS,
            "MEDIA_GROUP_DEBOUNCE_SECONDS",
        ),
        media_group_companion_text=(
            source.get("MEDIA_GROUP_COMPANION_TEXT", DEFAULT_COMPANION_TEXT).strip()
            or DEFAULT_COMPANION_TEXT
        ),
        port=_parse_port(source.get("PORT", ""), DEFAULT_PORT),
    )
