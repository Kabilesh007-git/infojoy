"""SQLite-backed user accounts, profiles, watchlists, and viewing history for INFOJOY."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Iterator
from typing import Any, Optional

from werkzeug.security import check_password_hash, generate_password_hash

_RE_USERNAME = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")
_RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserStore:
    """Thread-safe SQLite store for user authentication, watchlists, and viewing history."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection that is committed/rolled back and always closed.

        ``sqlite3.Connection`` as a context manager only commits; it does not
        close, which leaks handles and locks the DB file on Windows.
        """
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    preferred_quality TEXT NOT NULL DEFAULT 'auto',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS watchlist (
                    user_id INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    poster TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    rating TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'movie',
                    added_at REAL NOT NULL,
                    PRIMARY KEY (user_id, item_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS history (
                    user_id INTEGER NOT NULL,
                    item_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    poster TEXT NOT NULL DEFAULT '',
                    year TEXT NOT NULL DEFAULT '',
                    rating TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'movie',
                    progress_sec REAL NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    viewed_at REAL NOT NULL,
                    PRIMARY KEY (user_id, item_id),
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                """
            )

    @staticmethod
    def _public_user(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "email": row["email"],
            "display_name": row["display_name"] or row["username"],
            "preferred_quality": row["preferred_quality"] or "auto",
            "created_at": row["created_at"],
        }

    def register(
        self, username: str, email: str, password: str, display_name: str = ""
    ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        uname = str(username or "").strip()
        mail = str(email or "").strip().lower()
        pwd = str(password or "")
        dname = str(display_name or uname).strip()[:50]

        if not _RE_USERNAME.match(uname):
            return None, "Username must be 3-32 characters (letters, numbers, _, ., -)."
        if not _RE_EMAIL.match(mail) or len(mail) > 120:
            return None, "Please enter a valid email address."
        if len(pwd) < 8:
            return None, "Password must be at least 8 characters long."

        pwd_hash = generate_password_hash(pwd, method="pbkdf2:sha256")
        now = time.time()
        with self._lock, self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO users (username, email, password_hash, display_name, preferred_quality, created_at)
                    VALUES (?, ?, ?, ?, 'auto', ?)
                    """,
                    (uname, mail, pwd_hash, dname, now),
                )
                row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
                return self._public_user(row), None
            except sqlite3.IntegrityError:
                return None, "An account with that username or email already exists."

    def authenticate(self, identifier: str, password: str) -> Optional[dict[str, Any]]:
        ident = str(identifier or "").strip()
        pwd = str(password or "")
        if not ident or not pwd:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ? OR email = ?",
                (ident, ident.lower()),
            ).fetchone()
            if not row or not check_password_hash(row["password_hash"], pwd):
                return None
            return self._public_user(row)

    def get_user(self, user_id: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            return self._public_user(row) if row else None

    def update_profile(
        self, user_id: int, *, display_name: Optional[str] = None, preferred_quality: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        allowed_qualities = {"auto", "4K", "1080p", "720p", "480p"}
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            if not row:
                return None
            new_name = row["display_name"] if display_name is None else str(display_name).strip()[:50]
            new_qual = row["preferred_quality"]
            if preferred_quality is not None and str(preferred_quality) in allowed_qualities:
                new_qual = str(preferred_quality)
            conn.execute(
                "UPDATE users SET display_name = ?, preferred_quality = ? WHERE id = ?",
                (new_name or row["username"], new_qual, int(user_id)),
            )
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            return self._public_user(updated)

    def get_watchlist(self, user_id: int) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT item_id AS id, title, poster, year, rating, media_type, added_at
                FROM watchlist WHERE user_id = ? ORDER BY added_at DESC
                """,
                (int(user_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def toggle_watchlist(self, user_id: int, item: dict[str, Any]) -> tuple[bool, list[dict[str, Any]]]:
        item_id = str(item.get("id") or "").strip()[:120]
        if not item_id:
            return False, self.get_watchlist(user_id)
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM watchlist WHERE user_id = ? AND item_id = ?",
                (int(user_id), item_id),
            ).fetchone()
            if existing:
                conn.execute(
                    "DELETE FROM watchlist WHERE user_id = ? AND item_id = ?",
                    (int(user_id), item_id),
                )
                saved = False
            else:
                conn.execute(
                    """
                    INSERT INTO watchlist (user_id, item_id, title, poster, year, rating, media_type, added_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(user_id),
                        item_id,
                        str(item.get("title") or "Untitled")[:160],
                        str(item.get("poster") or "")[:500],
                        str(item.get("year") or "")[:16],
                        str(item.get("rating") or "")[:16],
                        str(item.get("media_type") or "movie")[:20],
                        time.time(),
                    ),
                )
                saved = True
        return saved, self.get_watchlist(user_id)

    def remove_watchlist(self, user_id: int, item_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM watchlist WHERE user_id = ? AND item_id = ?",
                (int(user_id), str(item_id or "").strip()),
            )
        return self.get_watchlist(user_id)

    def get_history(self, user_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT item_id AS id, title, poster, year, rating, media_type,
                       progress_sec, duration_sec, viewed_at
                FROM history WHERE user_id = ? ORDER BY viewed_at DESC LIMIT ?
                """,
                (int(user_id), max(1, min(50, int(limit)))),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_history(self, user_id: int, item: dict[str, Any]) -> list[dict[str, Any]]:
        item_id = str(item.get("id") or "").strip()[:120]
        if not item_id:
            return self.get_history(user_id)
        try:
            progress = max(0.0, float(item.get("progress_sec") or 0))
            duration = max(0.0, float(item.get("duration_sec") or 0))
        except (TypeError, ValueError):
            progress, duration = 0.0, 0.0

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO history (
                    user_id, item_id, title, poster, year, rating, media_type,
                    progress_sec, duration_sec, viewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, item_id) DO UPDATE SET
                    title = excluded.title,
                    poster = CASE WHEN excluded.poster != '' THEN excluded.poster ELSE history.poster END,
                    progress_sec = CASE WHEN excluded.progress_sec > 0 THEN excluded.progress_sec ELSE history.progress_sec END,
                    duration_sec = CASE WHEN excluded.duration_sec > 0 THEN excluded.duration_sec ELSE history.duration_sec END,
                    viewed_at = excluded.viewed_at
                """,
                (
                    int(user_id),
                    item_id,
                    str(item.get("title") or "Untitled")[:160],
                    str(item.get("poster") or "")[:500],
                    str(item.get("year") or "")[:16],
                    str(item.get("rating") or "")[:16],
                    str(item.get("media_type") or "movie")[:20],
                    progress,
                    duration,
                    time.time(),
                ),
            )
        return self.get_history(user_id)

    def clear_history(self, user_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM history WHERE user_id = ?", (int(user_id),))
