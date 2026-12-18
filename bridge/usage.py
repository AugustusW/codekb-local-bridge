"""Token usage ledger in SQLite.

Kept in its own volume, apart from the vector data: wiping vectors to re-run an analysis
must not reset the spending counters. A request first reserves its worst case, then
settles to the real figure, so concurrent requests cannot all see "still under the limit"
and overshoot together. A reservation whose request was already billed upstream but whose
caller disconnected is never released (over-counting is the safe side).
"""

import sqlite3
import threading


class UsageLedger:
    def __init__(self, path: str):
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()

    def open(self) -> None:
        if self._conn is not None:
            return
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL,
                tokens INTEGER NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('reserved', 'settled', 'released')))"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS usage_day ON usage (day)")
        self._conn = conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _sum(self, where: str = "", params: tuple = ()) -> int:
        sql = "SELECT COALESCE(SUM(tokens), 0) FROM usage WHERE state != 'released'"
        row = self._conn.execute(sql + where, params).fetchone()
        return int(row[0])

    def reserve(self, day: str, tokens: int, daily_limit: int, total_limit: int) -> int | None:
        with self._lock:
            # IMMEDIATE takes the write lock before reading, so check-then-insert is atomic
            # across connections and processes.
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._sum(" AND day = ?", (day,)) + tokens > daily_limit:
                    self._conn.execute("ROLLBACK")
                    return None
                if total_limit > 0 and self._sum() + tokens > total_limit:
                    self._conn.execute("ROLLBACK")
                    return None
                cur = self._conn.execute(
                    "INSERT INTO usage (day, tokens, state) VALUES (?, ?, 'reserved')", (day, int(tokens))
                )
                self._conn.execute("COMMIT")
                return int(cur.lastrowid)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def settle(self, reservation_id: int, actual_tokens: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE usage SET tokens = ?, state = 'settled' WHERE id = ? AND state = 'reserved'",
                (int(actual_tokens), reservation_id),
            )

    def release(self, reservation_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE usage SET state = 'released' WHERE id = ? AND state = 'reserved'", (reservation_id,)
            )

    def day_total(self, day: str) -> int:
        with self._lock:
            return self._sum(" AND day = ?", (day,))

    def grand_total(self) -> int:
        with self._lock:
            return self._sum()

    def reserved_total(self) -> int:
        """Tokens held by reservations not yet settled or released (included in the totals)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) FROM usage WHERE state = 'reserved'"
            ).fetchone()
            return int(row[0])
