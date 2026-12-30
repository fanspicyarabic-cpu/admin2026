"""SQLite persistence layer for the Telegram Channel Manager bot.

Manages three core tables:
- ``settings``: Active target ``channel_id`` and optional template settings.
- ``buttons``: Dynamic inline URL buttons (``id``, ``label``, ``url``, ``row_order``).
- ``posts``: Published bot posts (``post_key``, ``channel_id``, ``message_id``,
  ``is_media``, ``caption``, ``created_at``).

An auxiliary ``post_messages`` table tracks extra message IDs belonging to a
single ``post_key`` (such as media-group items and optional companion button
messages) so ``/refreshbtns`` and ``/delpost`` handle albums cleanly.
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from cleaner import validate_button_url

SETTING_CHANNEL_ID = "channel_id"
SETTING_HEADER = "header"
SETTING_FOOTER = "footer"
SETTING_COMPANION_TEXT = "companion_text"


@dataclass(frozen=True)
class Button:
    """Represents a row from the ``buttons`` table."""

    id: int
    label: str
    url: str
    row_order: int


@dataclass(frozen=True)
class Post:
    """Represents a row from the ``posts`` table."""

    post_key: str
    channel_id: str
    message_id: int
    is_media: bool
    caption: str
    created_at: str


@dataclass(frozen=True)
class PostMessage:
    """Tracks an individual Telegram message belonging to a tracked post."""

    message_id: int
    role: str  # "item" or "companion"


@dataclass(frozen=True)
class ArchiveItem:
    """Represents a scanned channel archive item stored in ``archive_items``."""

    channel_id: str
    message_id: int
    media_group_id: str | None
    kind: str  # "text", "media", "album_head", "album_item", "album_member", "missing", "other"
    album_head_id: int | None
    original_text: str
    cleaned_text: str
    has_expected_buttons: bool
    needs_edit: bool
    reason: str
    status: str  # "scanned", "edited", "markup_only_edited", "unchanged", "missing", "skipped", "unsupported", "failed"
    error: str
    updated_at: str


@dataclass(frozen=True)
class ArchiveJob:
    """Checkpoint record enabling chunked scanning/applying and resume."""

    channel_id: str
    start_id: int
    end_id: int
    phase: str  # "scanning", "ready", "applying", "done", "stopped"
    last_scanned_id: int
    last_applied_id: int
    updated_at: str


def _utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Database:
    """Thread-safe SQLite wrapper for bot configuration, buttons, and posts."""

    def __init__(self, db_path: str = "channel_bot.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            parent = Path(db_path).parent
            if str(parent) not in {"", "."}:
                parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")

    def __enter__(self) -> Database:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            self._conn.close()

    def init_db(
        self,
        *,
        default_channel_id: str = "",
        default_sub_text: str = "",
        default_sub_url: str = "",
        default_header: str = "",
        default_footer: str = "",
        default_companion_text: str = "روابط مهمة | Quick Links",
    ) -> None:
        """Create schema tables if missing and seed initial defaults once."""
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS buttons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    url TEXT NOT NULL,
                    row_order INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS posts (
                    post_key TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    is_media INTEGER NOT NULL DEFAULT 0,
                    caption TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS post_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_key TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT 'item',
                    FOREIGN KEY (post_key) REFERENCES posts(post_key) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_posts_created_at
                    ON posts(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_post_messages_key
                    ON post_messages(post_key);

                CREATE TABLE IF NOT EXISTS archive_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    media_group_id TEXT,
                    kind TEXT NOT NULL,
                    album_head_id INTEGER,
                    original_text TEXT NOT NULL DEFAULT '',
                    cleaned_text TEXT NOT NULL DEFAULT '',
                    has_expected_buttons INTEGER NOT NULL DEFAULT 0,
                    needs_edit INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'scanned',
                    error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    UNIQUE(channel_id, message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_archive_items_lookup
                    ON archive_items(channel_id, needs_edit, status, message_id);

                CREATE TABLE IF NOT EXISTS archive_jobs (
                    channel_id TEXT PRIMARY KEY,
                    start_id INTEGER NOT NULL,
                    end_id INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    last_scanned_id INTEGER NOT NULL DEFAULT 0,
                    last_applied_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            now = _utc_now_iso()
            seed_settings = {
                SETTING_CHANNEL_ID: default_channel_id.strip(),
                SETTING_HEADER: default_header.strip(),
                SETTING_FOOTER: default_footer.strip(),
                SETTING_COMPANION_TEXT: default_companion_text.strip(),
            }
            for key, value in seed_settings.items():
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (key, value, now),
                )

            # Seed a default subscribe button only when the table is empty and URL is valid.
            count = self._conn.execute("SELECT COUNT(*) FROM buttons").fetchone()[0]
            normalized_url = validate_button_url(default_sub_url) if default_sub_url else None
            if count == 0 and default_sub_text.strip() and normalized_url:
                self._conn.execute(
                    """
                    INSERT INTO buttons (label, url, row_order)
                    VALUES (?, ?, ?)
                    """,
                    (default_sub_text.strip(), normalized_url, 0),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: str = "") -> str:
        """Fetch a single setting value, returning ``default`` if absent."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        return row["value"] if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        """Insert or update a setting value."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _utc_now_iso()),
            )
            self._conn.commit()

    def get_channel_id(self) -> str:
        """Return the currently active target channel ID (empty if unset)."""
        return self.get_setting(SETTING_CHANNEL_ID, "").strip()

    def set_channel_id(self, channel_id: str) -> None:
        """Persist the active target channel ID."""
        self.set_setting(SETTING_CHANNEL_ID, channel_id.strip())

    def get_templates(self) -> tuple[str, str, str]:
        """Return ``(header, footer, companion_text)`` from ``settings``."""
        return (
            self.get_setting(SETTING_HEADER, ""),
            self.get_setting(SETTING_FOOTER, ""),
            self.get_setting(SETTING_COMPANION_TEXT, "روابط مهمة | Quick Links"),
        )

    # ------------------------------------------------------------------
    # Inline URL buttons
    # ------------------------------------------------------------------
    def list_buttons(self) -> list[Button]:
        """Return all configured inline URL buttons ordered by row and ID."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, label, url, row_order FROM buttons ORDER BY row_order ASC, id ASC"
            ).fetchall()
        return [
            Button(
                id=int(row["id"]),
                label=row["label"],
                url=row["url"],
                row_order=int(row["row_order"]),
            )
            for row in rows
        ]

    def add_button(self, label: str, url: str, row_order: int | None = None) -> Button:
        """Insert a new button row and return the created ``Button``."""
        clean_label = label.strip()
        if not clean_label:
            raise ValueError("Button label cannot be empty.")
        normalized_url = validate_button_url(url)
        if normalized_url is None:
            raise ValueError(
                "Invalid button URL. Use http://, https://, or t.me/ links."
            )

        with self._lock:
            if row_order is None:
                row = self._conn.execute(
                    "SELECT COALESCE(MAX(row_order), -1) + 1 FROM buttons"
                ).fetchone()
                next_order = int(row[0])
            else:
                next_order = int(row_order)

            cursor = self._conn.execute(
                "INSERT INTO buttons (label, url, row_order) VALUES (?, ?, ?)",
                (clean_label, normalized_url, next_order),
            )
            self._conn.commit()
            button_id = int(cursor.lastrowid)

        return Button(
            id=button_id,
            label=clean_label,
            url=normalized_url,
            row_order=next_order,
        )

    def delete_button(self, button_id: int) -> bool:
        """Delete a button by ID. Returns True if a row was removed."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM buttons WHERE id = ?",
                (int(button_id),),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Tracked posts
    # ------------------------------------------------------------------
    def _generate_post_key(self) -> str:
        """Generate a unique 6-character lowercase hex post key."""
        for _ in range(20):
            candidate = secrets.token_hex(3)
            exists = self._conn.execute(
                "SELECT 1 FROM posts WHERE post_key = ?",
                (candidate,),
            ).fetchone()
            if exists is None:
                return candidate
        return secrets.token_hex(6)

    def record_post(
        self,
        *,
        channel_id: str,
        message_id: int,
        is_media: bool,
        caption: str,
        extra_message_ids: Iterable[int] = (),
        companion_message_id: int | None = None,
        post_key: str | None = None,
    ) -> Post:
        """Store a newly published channel post and return its ``Post`` object."""
        created_at = _utc_now_iso()
        with self._lock:
            key = post_key or self._generate_post_key()
            self._conn.execute(
                """
                INSERT INTO posts (post_key, channel_id, message_id, is_media, caption, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (key, str(channel_id), int(message_id), int(bool(is_media)), caption, created_at),
            )

            seen_ids: set[int] = set()
            for item_id in (message_id, *extra_message_ids):
                int_id = int(item_id)
                if int_id not in seen_ids:
                    seen_ids.add(int_id)
                    self._conn.execute(
                        """
                        INSERT INTO post_messages (post_key, message_id, role)
                        VALUES (?, ?, 'item')
                        """,
                        (key, int_id),
                    )
            if companion_message_id is not None:
                comp_id = int(companion_message_id)
                self._conn.execute(
                    """
                    INSERT INTO post_messages (post_key, message_id, role)
                    VALUES (?, ?, 'companion')
                    """,
                    (key, comp_id),
                )
            self._conn.commit()

        return Post(
            post_key=key,
            channel_id=str(channel_id),
            message_id=int(message_id),
            is_media=bool(is_media),
            caption=caption,
            created_at=created_at,
        )

    def get_post(self, post_key: str) -> Post | None:
        """Fetch a single tracked post by ``post_key``."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT post_key, channel_id, message_id, is_media, caption, created_at
                FROM posts
                WHERE post_key = ?
                """,
                (post_key.strip().lower(),),
            ).fetchone()
        if row is None:
            return None
        return Post(
            post_key=row["post_key"],
            channel_id=row["channel_id"],
            message_id=int(row["message_id"]),
            is_media=bool(row["is_media"]),
            caption=row["caption"],
            created_at=row["created_at"],
        )

    def get_post_messages(self, post_key: str) -> list[PostMessage]:
        """Return all Telegram message IDs linked to ``post_key``."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT message_id, role
                FROM post_messages
                WHERE post_key = ?
                ORDER BY id ASC
                """,
                (post_key.strip().lower(),),
            ).fetchall()
        return [
            PostMessage(message_id=int(row["message_id"]), role=row["role"])
            for row in rows
        ]

    def list_posts(self, limit: int = 15) -> list[Post]:
        """Return the most recently tracked posts up to ``limit`` rows."""
        safe_limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT post_key, channel_id, message_id, is_media, caption, created_at
                FROM posts
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            Post(
                post_key=row["post_key"],
                channel_id=row["channel_id"],
                message_id=int(row["message_id"]),
                is_media=bool(row["is_media"]),
                caption=row["caption"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def update_post_caption(self, post_key: str, new_caption: str) -> bool:
        """Update the stored caption/text for ``post_key``."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE posts SET caption = ? WHERE post_key = ?",
                (new_caption, post_key.strip().lower()),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def delete_post(self, post_key: str) -> bool:
        """Delete a tracked post (and cascaded ``post_messages`` rows)."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM posts WHERE post_key = ?",
                (post_key.strip().lower(),),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # Archive scan & apply items
    # ------------------------------------------------------------------
    def clear_archive_items(self, channel_id: str, start_id: int, end_id: int) -> int:
        """Remove prior scan records in ``[start_id, end_id]`` for ``channel_id``."""
        with self._lock:
            cursor = self._conn.execute(
                """
                DELETE FROM archive_items
                WHERE channel_id = ? AND message_id BETWEEN ? AND ?
                """,
                (str(channel_id), int(start_id), int(end_id)),
            )
            self._conn.commit()
            return cursor.rowcount

    def upsert_archive_item(
        self,
        *,
        channel_id: str,
        message_id: int,
        media_group_id: str | None,
        kind: str,
        album_head_id: int | None,
        original_text: str,
        cleaned_text: str,
        has_expected_buttons: bool,
        needs_edit: bool,
        reason: str,
        status: str = "scanned",
        error: str = "",
    ) -> None:
        """Insert or update a scanned archive item."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO archive_items (
                    channel_id, message_id, media_group_id, kind, album_head_id,
                    original_text, cleaned_text, has_expected_buttons, needs_edit,
                    reason, status, error, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, message_id) DO UPDATE SET
                    media_group_id = excluded.media_group_id,
                    kind = excluded.kind,
                    album_head_id = excluded.album_head_id,
                    original_text = excluded.original_text,
                    cleaned_text = excluded.cleaned_text,
                    has_expected_buttons = excluded.has_expected_buttons,
                    needs_edit = excluded.needs_edit,
                    reason = excluded.reason,
                    status = excluded.status,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    str(channel_id),
                    int(message_id),
                    media_group_id,
                    kind,
                    int(album_head_id) if album_head_id is not None else None,
                    original_text,
                    cleaned_text,
                    int(bool(has_expected_buttons)),
                    int(bool(needs_edit)),
                    reason,
                    status,
                    error,
                    _utc_now_iso(),
                ),
            )
            self._conn.commit()

    def get_archive_item(
        self,
        channel_id: str,
        message_id: int,
    ) -> ArchiveItem | None:
        """Fetch a single scanned archive item by channel and message ID."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT channel_id, message_id, media_group_id, kind, album_head_id,
                       original_text, cleaned_text, has_expected_buttons, needs_edit,
                       reason, status, error, updated_at
                FROM archive_items
                WHERE channel_id = ? AND message_id = ?
                """,
                (str(channel_id), int(message_id)),
            ).fetchone()
        if row is None:
            return None
        return ArchiveItem(
            channel_id=row["channel_id"],
            message_id=int(row["message_id"]),
            media_group_id=row["media_group_id"],
            kind=row["kind"],
            album_head_id=(
                int(row["album_head_id"]) if row["album_head_id"] is not None else None
            ),
            original_text=row["original_text"],
            cleaned_text=row["cleaned_text"],
            has_expected_buttons=bool(row["has_expected_buttons"]),
            needs_edit=bool(row["needs_edit"]),
            reason=row["reason"],
            status=row["status"],
            error=row["error"],
            updated_at=row["updated_at"],
        )

    def list_archive_items_needing_edit(
        self,
        channel_id: str,
        start_id: int,
        end_id: int,
        *,
        only_pending: bool = False,
        after_message_id: int = 0,
        limit: int | None = None,
    ) -> list[ArchiveItem]:
        """Return actionable ``needs_edit`` items (excluding ``album_member``)."""
        conditions = [
            "channel_id = ?",
            "message_id BETWEEN ? AND ?",
            "needs_edit = 1",
            "kind != 'album_member'",
            "message_id > ?",
        ]
        params: list[object] = [
            str(channel_id),
            int(start_id),
            int(end_id),
            int(after_message_id),
        ]
        if only_pending:
            conditions.append("status = 'scanned'")
        sql = (
            "SELECT channel_id, message_id, media_group_id, kind, album_head_id, "
            "original_text, cleaned_text, has_expected_buttons, needs_edit, "
            "reason, status, error, updated_at "
            "FROM archive_items "
            f"WHERE {' AND '.join(conditions)} "
            "ORDER BY message_id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            ArchiveItem(
                channel_id=row["channel_id"],
                message_id=int(row["message_id"]),
                media_group_id=row["media_group_id"],
                kind=row["kind"],
                album_head_id=(
                    int(row["album_head_id"]) if row["album_head_id"] is not None else None
                ),
                original_text=row["original_text"],
                cleaned_text=row["cleaned_text"],
                has_expected_buttons=bool(row["has_expected_buttons"]),
                needs_edit=bool(row["needs_edit"]),
                reason=row["reason"],
                status=row["status"],
                error=row["error"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def update_archive_item_status(
        self,
        channel_id: str,
        message_id: int,
        status: str,
        error: str = "",
    ) -> bool:
        """Update the apply-phase outcome status for a scanned archive item."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE archive_items
                SET status = ?, error = ?, updated_at = ?
                WHERE channel_id = ? AND message_id = ?
                """,
                (status, error, _utc_now_iso(), str(channel_id), int(message_id)),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def get_archive_job(self, channel_id: str) -> ArchiveJob | None:
        """Fetch the saved checkpoint job for ``channel_id`` if present."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT channel_id, start_id, end_id, phase,
                       last_scanned_id, last_applied_id, updated_at
                FROM archive_jobs
                WHERE channel_id = ?
                """,
                (str(channel_id),),
            ).fetchone()
        if row is None:
            return None
        return ArchiveJob(
            channel_id=row["channel_id"],
            start_id=int(row["start_id"]),
            end_id=int(row["end_id"]),
            phase=row["phase"],
            last_scanned_id=int(row["last_scanned_id"]),
            last_applied_id=int(row["last_applied_id"]),
            updated_at=row["updated_at"],
        )

    def upsert_archive_job(
        self,
        *,
        channel_id: str,
        start_id: int,
        end_id: int,
        phase: str,
        last_scanned_id: int = 0,
        last_applied_id: int = 0,
    ) -> None:
        """Persist or update the checkpoint state for a chunked archive job."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO archive_jobs (
                    channel_id, start_id, end_id, phase,
                    last_scanned_id, last_applied_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    start_id = excluded.start_id,
                    end_id = excluded.end_id,
                    phase = excluded.phase,
                    last_scanned_id = excluded.last_scanned_id,
                    last_applied_id = excluded.last_applied_id,
                    updated_at = excluded.updated_at
                """,
                (
                    str(channel_id),
                    int(start_id),
                    int(end_id),
                    phase,
                    int(last_scanned_id),
                    int(last_applied_id),
                    _utc_now_iso(),
                ),
            )
            self._conn.commit()

    def delete_archive_job(self, channel_id: str) -> bool:
        """Remove a saved archive checkpoint for ``channel_id``."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM archive_jobs WHERE channel_id = ?",
                (str(channel_id),),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def get_archive_scan_summary(
        self,
        channel_id: str,
        start_id: int,
        end_id: int,
    ) -> dict[str, int]:
        """Return aggregated counts for a scanned archive range."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT kind, needs_edit, status, COUNT(*) AS cnt
                FROM archive_items
                WHERE channel_id = ? AND message_id BETWEEN ? AND ?
                GROUP BY kind, needs_edit, status
                """,
                (str(channel_id), int(start_id), int(end_id)),
            ).fetchall()

        summary = {
            "total": 0,
            "single_posts": 0,
            "albums": 0,
            "album_items": 0,
            "album_members": 0,
            "needs_edit": 0,
            "missing": 0,
            "clean": 0,
            "other": 0,
        }
        for row in rows:
            cnt = int(row["cnt"])
            kind = row["kind"]
            needs_edit = bool(row["needs_edit"])
            summary["total"] += cnt
            if kind in {"text", "media"}:
                summary["single_posts"] += cnt
            elif kind == "album_head":
                summary["albums"] += cnt
            elif kind == "album_item":
                summary["album_items"] += cnt
            elif kind == "album_member":
                summary["album_members"] += cnt
            elif kind == "missing":
                summary["missing"] += cnt
            else:
                summary["other"] += cnt

            if needs_edit and kind != "album_member":
                summary["needs_edit"] += cnt
            elif kind in {"text", "media", "album_head", "album_item"} and not needs_edit:
                summary["clean"] += cnt
        return summary

    def get_archive_apply_summary(
        self,
        channel_id: str,
        start_id: int,
        end_id: int,
    ) -> dict[str, int]:
        """Return apply-phase outcome counts directly from SQLite."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT kind, needs_edit, status, error, COUNT(*) AS cnt
                FROM archive_items
                WHERE channel_id = ? AND message_id BETWEEN ? AND ?
                GROUP BY kind, needs_edit, status, error
                """,
                (str(channel_id), int(start_id), int(end_id)),
            ).fetchall()

        counts = {
            "needs_edit_total": 0,
            "edited": 0,
            "album_caption_only": 0,
            "markup_only_edited": 0,
            "unchanged": 0,
            "missing": 0,
            "unsupported": 0,
            "failed": 0,
            "pending": 0,
            "album_members": 0,
        }
        for row in rows:
            cnt = int(row["cnt"])
            kind = row["kind"]
            needs_edit = bool(row["needs_edit"])
            status = row["status"]
            error = row["error"] or ""
            if kind == "missing":
                counts["missing"] += cnt
                continue
            if kind == "album_member":
                counts["album_members"] += cnt
                continue
            if status == "edited":
                counts["edited"] += cnt
                counts["needs_edit_total"] += cnt
                if "caption_only_buttons_unsupported" in error:
                    counts["album_caption_only"] += cnt
            elif status == "markup_only_edited":
                counts["markup_only_edited"] += cnt
                counts["needs_edit_total"] += cnt
            elif status == "unchanged":
                counts["unchanged"] += cnt
                if needs_edit:
                    counts["needs_edit_total"] += cnt
            elif status == "missing":
                counts["missing"] += cnt
                if needs_edit:
                    counts["needs_edit_total"] += cnt
            elif status == "unsupported":
                counts["unsupported"] += cnt
                if needs_edit:
                    counts["needs_edit_total"] += cnt
            elif status == "failed":
                counts["failed"] += cnt
                if needs_edit:
                    counts["needs_edit_total"] += cnt
            elif status == "scanned" and needs_edit:
                counts["pending"] += cnt
                counts["needs_edit_total"] += cnt
        return counts

    def get_archive_error_samples(
        self,
        channel_id: str,
        start_id: int,
        end_id: int,
        *,
        status: str = "unsupported",
        limit: int = 5,
    ) -> list[tuple[int, str]]:
        """Return sample ``(message_id, error)`` rows for reporting."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT message_id, error
                FROM archive_items
                WHERE channel_id = ?
                  AND message_id BETWEEN ? AND ?
                  AND status = ?
                ORDER BY message_id ASC
                LIMIT ?
                """,
                (str(channel_id), int(start_id), int(end_id), status, max(1, int(limit))),
            ).fetchall()
        return [(int(row["message_id"]), row["error"] or "") for row in rows]
