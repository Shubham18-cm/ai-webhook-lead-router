"""SQLite checkpoints with OS-released interprocess locks over a bounded set of stripes."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from .models import IncomingLeadWebhook


class Busy(Exception):
    pass


class Conflict(Exception):
    pass


class NeedsReview(Exception):
    """A process stopped between a remote side effect and its local acknowledgement."""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def identity(lead: IncomingLeadWebhook) -> str:
    return digest(f"{lead.email}|{lead.source}|{lead.submitted_at.date().isoformat()}")


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.locks = Path(str(path) + ".locks")
        self.locks.mkdir(mode=0o700, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS deliveries (
                    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                    qualification TEXT, crm TEXT, receipt TEXT, slack_payload TEXT
                )
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def claim(self, key: str, fingerprint: str):
        lock = FileLock(self.locks / digest(key)[:2], timeout=1)
        try:
            lock.acquire()
        except Timeout as exc:
            raise Busy from exc
        try:
            with closing(self.connect()) as db:
                db.execute(
                    "INSERT OR IGNORE INTO deliveries(key,fingerprint,state) VALUES(?,?,'new')",
                    (key, fingerprint),
                )
                row = db.execute("SELECT * FROM deliveries WHERE key=?", (key,)).fetchone()
                if row["fingerprint"] != fingerprint:
                    raise Conflict
                yield row
        finally:
            lock.release()

    def save(self, key: str, state: str, **values):
        if not set(values) <= {"qualification", "crm", "receipt", "slack_payload"}:
            raise ValueError("Unknown checkpoint column")
        fields = ["state=?", *(f"{field}=?" for field in values)]
        with closing(self.connect()) as db:
            db.execute(
                f"UPDATE deliveries SET {', '.join(fields)} WHERE key=?",
                (state, *values.values(), key),
            )

    def stats(self):
        with closing(self.connect()) as db:
            return dict(
                db.execute("SELECT state, COUNT(*) FROM deliveries GROUP BY state").fetchall()
            )

    def captures(self):
        with closing(self.connect()) as db:
            return [
                json.loads(row[0])
                for row in db.execute(
                    "SELECT slack_payload FROM deliveries WHERE slack_payload IS NOT NULL "
                    "ORDER BY rowid"
                )
            ]
