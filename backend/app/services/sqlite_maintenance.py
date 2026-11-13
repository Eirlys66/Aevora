"""Best-effort idle WAL compaction; never waits for an active reader/writer."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from ..config import Settings

CHECKPOINT_INTERVAL_SECONDS = 60.0


def wal_size(settings: Settings) -> int:
    try:
        return Path(str(settings.db_path) + "-wal").stat().st_size
    except FileNotFoundError:
        return 0


def checkpoint_if_idle(settings: Settings) -> dict:
    # A read-only connection avoids connect()'s journal-mode negotiation. A
    # writable, zero-timeout connection is opened only once the job queue is idle.
    uri = settings.db_path.resolve().as_uri()
    ro = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0, isolation_level=None)
    try:
        if ro.execute("SELECT 1 FROM jobs WHERE status IN ('queued','leased','running') LIMIT 1").fetchone():
            return {"status": "skipped", "reason": "active_jobs"}
        if ro.execute("SELECT 1 FROM daily_turns WHERE status='pending' LIMIT 1").fetchone():
            return {"status": "skipped", "reason": "active_turn"}
    finally:
        ro.close()
    conn = sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0, isolation_level=None)
    try:
        # SQLite arbitrates races with all six background loops and other
        # processes: busy=1 means keep the WAL and retry on the next idle tick.
        busy, pages, checkpointed = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return {"status": "busy" if busy else "completed", "pages": pages,
                "checkpointed": checkpointed, "wal_bytes": wal_size(settings)}
    except sqlite3.OperationalError as exc:
        return {"status": "busy", "reason": str(exc)}
    finally:
        conn.close()
