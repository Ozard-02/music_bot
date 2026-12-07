"""Durable outbox for Telegram notifications (stdlib only).

A failed send used to be logged and dropped.  Notifications are now written to
a small SQLite outbox and retried in the background; they survive bot restarts
and short Telegram connection resets.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path


class NotificationOutbox:
    def __init__(self, path: str | Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(self._path), check_same_thread=False, timeout=10
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_due "
            "ON notifications(next_attempt_at, id)"
        )
        self._conn.commit()
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    def add(self, chat_id: int, text: str) -> int | None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            with self._conn:
                cursor = self._conn.execute(
                    "INSERT INTO notifications "
                    "(chat_id, text, created_at, next_attempt_at) "
                    "VALUES (?, ?, ?, ?)",
                    (chat_id, text, now, now),
                )
                return cursor.lastrowid

    def due(self, limit: int = 20) -> list[dict]:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notifications WHERE next_attempt_at <= ? "
                "ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_sent(self, notification_id: int) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM notifications WHERE id=?", (notification_id,)
                )

    def mark_failed(
        self, notification_id: int, delay: float, error: str = ""
    ) -> None:
        delay = max(0.0, float(delay))
        next_at = (
            datetime.now(timezone.utc) + timedelta(seconds=delay)
        ).isoformat()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE notifications SET attempts=attempts+1, "
                    "next_attempt_at=?, last_error=? WHERE id=?",
                    (next_at, error[:500], notification_id),
                )

    def drop(self, notification_id: int) -> None:
        self.mark_sent(notification_id)

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM notifications"
            ).fetchone()
            return int(row[0]) if row else 0
