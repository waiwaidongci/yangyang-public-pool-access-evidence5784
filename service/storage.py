"""Connection lifecycle and atomic schema updates for concurrent callers."""
from contextlib import contextmanager
from pathlib import Path
import os
import sqlite3
import threading
import time


class Storage:
    def __init__(self, path, configure):
        self.path = Path(path)
        self.configure = configure
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite's in-commit auto-checkpoint threshold (pages).  The long
        # running server and the soak harness lower this to zero and drive
        # PASSIVE checkpoints from a dedicated thread so checkpoint I/O never
        # stalls a measured request; short-lived CLI/test stores keep SQLite's
        # default behaviour.
        self.autocheckpoint = int(os.getenv("SERVICE_WAL_AUTOCHECKPOINT", "1000"))
        self._checkpoint_stop = threading.Event()
        self._checkpoint_thread = None
        with self.connection() as db:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError(f"SQLite refused WAL for {self.path.name}")
            with self.transaction(db):
                db.execute("""
                    CREATE TABLE IF NOT EXISTS service_receipt(
                        request_id TEXT PRIMARY KEY,
                        action TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        response TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                db.execute("""
                    CREATE TABLE IF NOT EXISTS service_audit(
                        sequence INTEGER PRIMARY KEY,
                        action TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.configure(db)

    def start_checkpoint_loop(self, interval=3.0):
        """Run periodic PASSIVE WAL checkpoints on a daemon connection.

        Used by the HTTP server and the concurrency soak so a checkpoint's
        filesystem work happens outside request transactions.
        """
        if self._checkpoint_thread is not None or interval <= 0:
            return self._checkpoint_thread
        self.autocheckpoint = 0
        self._checkpoint_stop.clear()

        def loop():
            try:
                keeper = sqlite3.connect(self.path, timeout=5, isolation_level=None)
                keeper.execute("PRAGMA journal_mode=WAL")
                keeper.execute("PRAGMA synchronous=NORMAL")
                keeper.execute("PRAGMA wal_autocheckpoint=0")
            except sqlite3.Error:
                return
            while not self._checkpoint_stop.wait(interval):
                try:
                    keeper.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass
            keeper.close()

        thread = threading.Thread(target=loop, name="wal-checkpoint", daemon=True)
        thread.start()
        self._checkpoint_thread = thread
        return thread

    def close(self):
        self._checkpoint_stop.set()

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            # WAL + NORMAL keeps commit latency off the per-commit fsync path.
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute(f"PRAGMA wal_autocheckpoint={int(self.autocheckpoint)}")
            yield db
        finally:
            db.close()

    @staticmethod
    @contextmanager
    def transaction(db):
        # A single reservation avoids a deferred-reader upgrade race in WAL.
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.commit()
        except BaseException:
            db.rollback()
            raise

    def ready(self):
        with self.connection() as db:
            return (db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                    and db.execute("SELECT 1").fetchone()[0] == 1)
