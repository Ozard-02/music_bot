"""SQLite queue persistence for download jobs."""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone



class QueueManager:
    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    @property
    def db_path(self) -> str:
        return self._db_path

    def _connect(self):
        if self._conn is None:
            self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            # WAL lets readers (status/history) run alongside the worker's
            # writes without blocking each other.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            # The API process shares this DB with the bot/worker; wait instead
            # of failing instantly on a writer lock.
            self._conn.execute("PRAGMA busy_timeout=5000")
        return self._conn

    def _init_db(self):
        conn = self._connect()
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    input_type TEXT NOT NULL,
                    query TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    result_ok INTEGER DEFAULT 0,
                    result_skipped INTEGER DEFAULT 0,
                    result_failed INTEGER DEFAULT 0,
                    retries INTEGER DEFAULT 0,
                    error TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    folder TEXT NOT NULL,
                    quality TEXT NOT NULL DEFAULT 'LOSSLESS',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS failed_tracks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER NOT NULL,
                    track_title TEXT NOT NULL,
                    error TEXT,
                    failed_at TEXT NOT NULL,
                    FOREIGN KEY (item_id) REFERENCES queue(id)
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_failed_tracks_item
                ON failed_tracks(item_id)
            """)

            # Schema migrations (idempotent): add retry_at for exponential
            # backoff, then progress for live per-track download status
            try:
                conn.execute("ALTER TABLE queue ADD COLUMN retry_at TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE queue ADD COLUMN progress TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE queue ADD COLUMN user INTEGER")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE queue ADD COLUMN profile TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE queue ADD COLUMN quality TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("ALTER TABLE failed_tracks ADD COLUMN track_id TEXT")
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute(
                    "ALTER TABLE failed_tracks ADD COLUMN permanent INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute(
                    "ALTER TABLE queue ADD COLUMN deferred INTEGER DEFAULT 0"
                )
            except sqlite3.OperationalError:
                pass

    @property
    def path(self) -> str:
        return self._db_path

    def reset_running(self) -> int:
        """Requeue items stranded in 'running' by a killed bot process.

        Only the bot (the single queue worker) calls this. An API process
        opening the same DB must never reset a job that is still running.
        """
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    "UPDATE queue SET status='queued', started_at=NULL WHERE status='running'"
                )
                return cursor.rowcount

    def prune_history(self, days: int = 30) -> int:
        """Drop completed/failed rows older than `days` to keep queue.db small."""
        with self._lock:
            conn = self._connect()
            with conn:
                cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
                cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
                conn.execute(
                    "DELETE FROM failed_tracks WHERE item_id IN "
                    "(SELECT id FROM queue WHERE status IN ('done','failed') "
                    "AND completed_at IS NOT NULL AND completed_at < ?)",
                    (cutoff_iso,),
                )
                cursor = conn.execute(
                    "DELETE FROM queue WHERE status IN ('done','failed') "
                    "AND completed_at IS NOT NULL AND completed_at < ?",
                    (cutoff_iso,),
                )
                return cursor.rowcount

    def enqueue_unique(
        self,
        input_type: str,
        query: str,
        user: int | None = None,
        profile: str | None = None,
        quality: str | None = None,
    ) -> tuple[int, bool]:
        """Atomically check for existing + insert under a single lock.

        `profile` is the library profile name (a Navidrome username for API
        items); `quality` overrides the user/base quality for this item. Both
        are optional so Telegram and older API clients keep their behaviour.

        Returns (item_id, is_new) — closes the TOCTOU race of separate
        check-then-insert calls.
        """
        with self._lock:
            conn = self._connect()
            # `with conn` commits: without it the INSERT sat in an open
            # implicit transaction until some later write happened to
            # commit it, so a restart in between lost an item the user
            # had already been told was queued.
            with conn:
                existing = conn.execute(
                    "SELECT id FROM queue WHERE input_type=? AND query=? AND user IS ? "
                    "AND profile IS ? AND status IN ('queued', 'running')",
                    (input_type, query, user, profile),
                ).fetchone()
                if existing is not None:
                    return existing["id"], False
                now = datetime.now(timezone.utc).isoformat()
                cursor = conn.execute(
                    "INSERT INTO queue (input_type, query, created_at, user, profile, quality) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (input_type, query, now, user, profile, quality),
                )
                return cursor.lastrowid, True

    def dequeue(self) -> dict | None:
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                cursor = conn.execute(
                    "SELECT * FROM queue WHERE status='queued' AND (retry_at IS NULL OR retry_at <= ?) ORDER BY id LIMIT 1",
                    (now,),
                )
                row = cursor.fetchone()
                if not row:
                    return None
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE queue SET status='running', started_at=?, deferred=0 WHERE id=?",
                    (now, row["id"]),
                )
            item = dict(row)
            item["status"] = "running"
            item["started_at"] = now
            return item

    def get_item(self, item_id: int) -> dict | None:
        with self._lock:
            conn = self._connect()
            cursor = conn.execute("SELECT * FROM queue WHERE id=?", (item_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def requeue(self, item_id: int, delay: float = 0):
        """Move item back to queued, increment retry count, and optionally set retry_at."""
        with self._lock:
            conn = self._connect()
            with conn:
                if delay > 0:
                    retry_at = datetime.now(timezone.utc).timestamp() + delay
                    retry_at_iso = datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat()
                    conn.execute(
                        "UPDATE queue SET status='queued', retries=retries+1, retry_at=?, "
                        "deferred=0, progress=NULL WHERE id=?",
                        (retry_at_iso, item_id),
                    )
                else:
                    conn.execute(
                        "UPDATE queue SET status='queued', retries=retries+1, retry_at=NULL, "
                        "deferred=0, progress=NULL WHERE id=?",
                        (item_id,),
                    )

    def defer(self, item_id: int, delay: float):
        """Put an item back in the queue after `delay` without counting a retry.

        Used while the gateway is paused for browser verification: it is not
        the track's fault, so it must not consume MAX_QUEUE_RETRIES or
        MAX_TRACK_RETRIES.
        """
        with self._lock:
            conn = self._connect()
            with conn:
                retry_at = datetime.now(timezone.utc) + timedelta(
                    seconds=max(0.0, float(delay))
                )
                conn.execute(
                    "UPDATE queue SET status='queued', retry_at=?, error=NULL, "
                    "deferred=1, progress=NULL, started_at=NULL, completed_at=NULL WHERE id=?",
                    (retry_at.isoformat(), item_id),
                )

    def release_deferred(self) -> int:
        """Wake items paused for gateway verification once sessions are healthy.

        Only rows deferred by `defer()` (not ordinary failure backoffs) are
        released. Returns the number of released rows.
        """
        with self._lock:
            conn = self._connect()
            with conn:
                cursor = conn.execute(
                    "UPDATE queue SET retry_at=NULL, deferred=0 "
                    "WHERE status='queued' AND deferred=1"
                )
                return cursor.rowcount

    def get_next_retry_at(self, user_id: int | None = None) -> datetime | None:
        """Return the earliest retry_at of queued items, or None."""
        with self._lock:
            conn = self._connect()
            if user_id is None:
                cursor = conn.execute(
                    "SELECT MIN(retry_at) FROM queue WHERE status='queued' "
                    "AND retry_at IS NOT NULL"
                )
            else:
                cursor = conn.execute(
                    "SELECT MIN(retry_at) FROM queue WHERE status='queued' "
                    "AND retry_at IS NOT NULL AND user IS ?",
                    (user_id,),
                )
            row = cursor.fetchone()
        if row and row[0]:
            return datetime.fromisoformat(row[0])
        return None

    def retry_item(self, item_id: int, user_id: int | None = None) -> bool:
        """Manually requeue one item, resetting retries/backoff/error."""
        with self._lock:
            conn = self._connect()
            with conn:
                if user_id is None:
                    cursor = conn.execute(
                        "UPDATE queue SET status='queued', retries=0, retry_at=NULL, "
                        "deferred=0, error=NULL, progress=NULL, started_at=NULL, completed_at=NULL "
                        "WHERE id=? AND status != 'running'",
                        (item_id,),
                    )
                else:
                    cursor = conn.execute(
                        "UPDATE queue SET status='queued', retries=0, retry_at=NULL, "
                        "deferred=0, error=NULL, progress=NULL, started_at=NULL, completed_at=NULL "
                        "WHERE id=? AND status != 'running' AND user IS ?",
                        (item_id, user_id),
                    )
                # A manual retry must also clear the per-track give-up counter:
                # otherwise get_give_up_titles() skips every track that already
                # reached MAX_TRACK_RETRIES and the retry does nothing.
                if cursor.rowcount > 0:
                    conn.execute(
                        "DELETE FROM failed_tracks WHERE item_id=?", (item_id,)
                    )
                return cursor.rowcount > 0

    def mark_done(self, item_id: int, ok: int, skipped: int, failed: int):
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE queue SET status='done', completed_at=?, "
                    "result_ok=?, result_skipped=?, result_failed=?, progress=NULL WHERE id=?",
                    (now, ok, skipped, failed, item_id),
                )

    def mark_failed(self, item_id: int, error: str):
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE queue SET status='failed', completed_at=?, error=?, progress=NULL WHERE id=?",
                    (now, error, item_id),
                )

    def set_progress(self, item_id: int, text: str):
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "UPDATE queue SET progress=? WHERE id=?",
                    (text, item_id),
                )

    def get_status(self, user_id: int | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            where = "1=1"
            params: list = []
            if user_id is not None:
                where += " AND user IS ?"
                params.append(user_id)
            cur = conn.execute(
                f"SELECT status, COUNT(*) FROM queue WHERE {where} GROUP BY status",
                params,
            )
            counts = dict(cur.fetchall())
            cur = conn.execute(
                f"SELECT id FROM queue WHERE {where} AND status='queued' ORDER BY id LIMIT 1",
                params,
            )
            row = cur.fetchone()
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "done": counts.get("done", 0),
            "failed": counts.get("failed", 0),
            "next_id": row["id"] if row else None,
        }

    def get_running(self, user_id: int | None = None) -> list[dict]:
        with self._lock:
            conn = self._connect()
            if user_id is None:
                cursor = conn.execute(
                    "SELECT * FROM queue WHERE status='running' ORDER BY id"
                )
            else:
                cursor = conn.execute(
                    "SELECT * FROM queue WHERE status='running' AND user IS ? ORDER BY id",
                    (user_id,),
                )
            return [dict(row) for row in cursor.fetchall()]

    def log_failed_track(
        self,
        item_id: int,
        track_title: str,
        error: str | None = None,
        track_id: str | None = None,
        permanent: bool = False,
    ):
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "INSERT INTO failed_tracks "
                    "(item_id, track_title, error, track_id, permanent, failed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (item_id, track_title, error, track_id, 1 if permanent else 0, now),
                )

    def get_failed_tracks(self, item_id: int | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            conn = self._connect()
            if item_id:
                cursor = conn.execute(
                    "SELECT * FROM failed_tracks WHERE item_id=? ORDER BY id DESC LIMIT ?",
                    (item_id, limit),
                )
            else:
                cursor = conn.execute(
                    "SELECT * FROM failed_tracks ORDER BY id DESC LIMIT ?",
                    (limit,),
                )
            return [dict(row) for row in cursor.fetchall()]

    def get_give_up_titles(self, item_id: int, threshold: int) -> set[str]:
        """Tracks that should not be retried for this item.

        Returns track IDs when known (new rows) and titles for legacy rows, so
        two different songs sharing a title no longer give up together.
        Permanent failures are returned immediately; the rest after `threshold`
        attempts.
        """
        with self._lock:
            conn = self._connect()
            cursor = conn.execute(
                "SELECT COALESCE(NULLIF(track_id, ''), track_title) AS key, "
                "COUNT(*) AS n, SUM(COALESCE(permanent, 0)) AS perm "
                "FROM failed_tracks WHERE item_id=? GROUP BY key "
                "HAVING perm > 0 OR n >= ?",
                (item_id, threshold),
            )
            return {row["key"] for row in cursor.fetchall()}

    def purge_all(self, user_id: int | None = None) -> int:
        """Delete queued/done/failed rows (all users, or one user when given)."""
        with self._lock:
            conn = self._connect()
            with conn:
                if user_id is None:
                    conn.execute("DELETE FROM failed_tracks")
                    cursor = conn.execute("DELETE FROM queue")
                else:
                    conn.execute(
                        "DELETE FROM failed_tracks WHERE item_id IN "
                        "(SELECT id FROM queue WHERE user IS ?)",
                        (user_id,),
                    )
                    cursor = conn.execute(
                        "DELETE FROM queue WHERE user IS ?", (user_id,)
                    )
                return cursor.rowcount

    def get_history(self, limit: int = 10, user_id: int | None = None) -> list[dict]:
        with self._lock:
            conn = self._connect()
            if user_id is None:
                cursor = conn.execute(
                    "SELECT * FROM queue ORDER BY id DESC LIMIT ?",
                    (limit,),
                )
            else:
                cursor = conn.execute(
                    "SELECT * FROM queue WHERE user IS ? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                )
            return [dict(row) for row in cursor.fetchall()]

    def upsert_user(self, telegram_user_id: int, username: str, folder: str, quality: str):
        """Insert the user row, or refresh username/quality. The folder is
        sticky — once set on first interaction it never changes, so a renamed
        username doesn't orphan an existing library folder."""
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "INSERT INTO users (telegram_user_id, username, folder, quality, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(telegram_user_id) DO UPDATE SET "
                    "username=excluded.username, quality=excluded.quality, updated_at=excluded.updated_at",
                    (telegram_user_id, username, folder, quality, now, now),
                )

    def get_user(self, telegram_user_id: int) -> dict | None:
        with self._lock:
            conn = self._connect()
            cursor = conn.execute(
                "SELECT * FROM users WHERE telegram_user_id=?",
                (telegram_user_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_users(self) -> list[dict]:
        with self._lock:
            conn = self._connect()
            cursor = conn.execute("SELECT * FROM users ORDER BY telegram_user_id")
            return [dict(row) for row in cursor.fetchall()]

    def set_user_quality(self, telegram_user_id: int, quality: str):
        with self._lock:
            conn = self._connect()
            with conn:
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE users SET quality=?, updated_at=? WHERE telegram_user_id=?",
                    (quality, now, telegram_user_id),
                )
