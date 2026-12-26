"""Document history and delivery state. Only submitted content belongs here."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from spotter.models import AgentMessage, PollEvent, SentBatch, SessionState


class History:
    def __init__(self, home: Path):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        home.chmod(0o700)
        self.path = home / "history.db"
        # Restrict existing files too. Never chmod a link target or a shared inode.
        for suffix in ("", "-journal", "-wal", "-shm"):
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(
                    str(self.path) + suffix,
                    flags if suffix else flags | os.O_CREAT,
                    0o600,
                )
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("Unsafe history file")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    pending INTEGER NOT NULL,
                    visible INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS history_document ON history(path, session_id, id);
            """)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            yield db

    def append(self, session: SessionState, item: SentBatch | AgentMessage) -> dict:
        record = asdict(item)
        pending = isinstance(item, SentBatch)
        if not pending:
            record["kind"] = "agent"
        with self.connect() as db:
            cursor = db.execute(
                "INSERT INTO history(path, session_id, payload, pending) VALUES (?, ?, ?, ?)",
                (
                    str(session.file_path),
                    session.session_id,
                    json.dumps(record, ensure_ascii=False),
                    pending,
                ),
            )
            record["id"] = cursor.lastrowid
        return record

    def entries(self, session: SessionState, *, pending: bool = False) -> list[dict]:
        condition = "pending" if pending else "visible"
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, payload FROM history WHERE path=? AND session_id=? AND {condition}=1 ORDER BY id",
                (str(session.file_path), session.session_id),
            )
            return [dict(json.loads(payload), id=row_id) for row_id, payload in rows]

    def restore(self, session: SessionState) -> list[PollEvent]:
        events = []
        for entry in self.entries(session, pending=True):
            # A previous daemon's approval cannot authorize work in this one.
            events.append(
                PollEvent(
                    event_type="feedback",
                    history_id=entry["id"],
                    expired_approval=entry["kind"] == "approved",
                    general_message=entry["general_message"],
                    annotations=entry["annotations"],
                    ts=entry["ts"],
                )
            )
        return events

    def delivered(self, events: list[PollEvent]) -> None:
        ids = [(event.history_id,) for event in events if event.history_id is not None]
        if not ids:
            return
        with self.connect() as db:
            db.executemany("DELETE FROM history WHERE id=? AND visible=0", ids)
            db.executemany("UPDATE history SET pending=0 WHERE id=?", ids)

    def clear(self, session: SessionState) -> int:
        # Retain hidden pending rows only until their next poll.
        key = (str(session.file_path), session.session_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute(
                "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name='history'), 0)"
            ).fetchone()[0]
            db.execute(
                "DELETE FROM history WHERE path=? AND session_id=? AND pending=0", key
            )
            db.execute(
                "UPDATE history SET visible=0 WHERE path=? AND session_id=?", key
            )
        return last
