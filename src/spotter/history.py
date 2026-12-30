"""Document history and delivery state. Only submitted content belongs here."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from spotter import ensure_private_home
from spotter.models import AgentMessage, PollEvent, SentBatch, SessionState


def _path_is_file(path_str: str) -> bool:
    try:
        return Path(path_str).is_file()
    except OSError:
        return False


def _normalize_item_id(raw: str) -> str:
    return raw.strip().lstrip("#").upper()


def _normalize_changed_targets(raw_targets: list[str] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets or []:
        text = str(raw).strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ValueError("Changed target ID contains invalid control characters")
        if text.startswith("#"):
            text = text[1:].strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


class History:
    def __init__(self, home: Path):
        ensure_private_home(home)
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
                    visible INTEGER NOT NULL DEFAULT 1,
                    daemon_id TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS history_document ON history(path, session_id, id);
                CREATE TABLE IF NOT EXISTS report_dialogs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    project TEXT NOT NULL DEFAULT '',
                    tool TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    is_creator INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    last_opened_at REAL NOT NULL,
                    UNIQUE(path, session_id, tool, conversation_id)
                );
                CREATE INDEX IF NOT EXISTS report_dialogs_document
                    ON report_dialogs(path, session_id, is_creator DESC, last_opened_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_opened_at REAL NOT NULL,
                    UNIQUE(path, session_id)
                );
                CREATE INDEX IF NOT EXISTS reports_opened
                    ON reports(last_opened_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS reports_project
                    ON reports(project, last_opened_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS batch_counters (
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    next_batch INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(path, session_id)
                );
                CREATE TABLE IF NOT EXISTS item_replies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    history_id INTEGER NOT NULL,
                    batch_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    ts REAL NOT NULL,
                    changed_targets TEXT NOT NULL DEFAULT '[]'
                );
                CREATE INDEX IF NOT EXISTS item_replies_document
                    ON item_replies(path, session_id, item_id, id);
                CREATE TABLE IF NOT EXISTS history_items (
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    history_id INTEGER NOT NULL,
                    batch_id TEXT NOT NULL,
                    PRIMARY KEY(path, session_id, item_id)
                );
                CREATE INDEX IF NOT EXISTS history_items_history
                    ON history_items(path, session_id, history_id);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(history)")}
            if "daemon_id" not in columns:
                db.execute(
                    "ALTER TABLE history ADD COLUMN daemon_id TEXT NOT NULL DEFAULT ''"
                )
            reply_columns = {row[1] for row in db.execute("PRAGMA table_info(item_replies)")}
            if "changed_targets" not in reply_columns:
                db.execute(
                    "ALTER TABLE item_replies ADD COLUMN changed_targets TEXT NOT NULL DEFAULT '[]'"
                )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            yield db

    def append(
        self,
        session: SessionState,
        item: SentBatch | AgentMessage,
        *,
        daemon_id: str = "",
    ) -> dict:
        record = asdict(item)
        pending = isinstance(item, SentBatch)
        key = (str(session.file_path), session.session_id)
        if not pending:
            record["kind"] = "agent"
            with self.connect() as db:
                cursor = db.execute(
                    "INSERT INTO history(path, session_id, payload, pending, daemon_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (*key, json.dumps(record, ensure_ascii=False), 0, ""),
                )
                record["id"] = cursor.lastrowid
            return record

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT next_batch FROM batch_counters WHERE path=? AND session_id=?",
                key,
            ).fetchone()
            if row is not None:
                batch_num = int(row[0])
            else:
                existing_rows = db.execute(
                    "SELECT payload FROM history WHERE path=? AND session_id=?",
                    key,
                ).fetchall()
                non_agent = 0
                max_existing = 0
                for (raw_payload,) in existing_rows:
                    existing = json.loads(raw_payload)
                    if existing.get("kind") == "agent":
                        continue
                    non_agent += 1
                    existing_bid = str(existing.get("batch_id") or "")
                    if existing_bid.startswith("B") and existing_bid[1:].isdigit():
                        max_existing = max(max_existing, int(existing_bid[1:]))
                batch_num = max(non_agent, max_existing) + 1
            db.execute(
                "INSERT INTO batch_counters(path, session_id, next_batch) VALUES (?, ?, ?) "
                "ON CONFLICT(path, session_id) DO UPDATE SET next_batch=excluded.next_batch",
                (*key, batch_num + 1),
            )

            batch_id = f"B{batch_num}"
            items: list[dict] = []
            item_idx = 1
            general_text = (record.get("general_message") or "").strip()
            if general_text:
                items.append(
                    {
                        "item_id": f"{batch_id}.{item_idx}",
                        "batch_id": batch_id,
                        "kind": "general",
                        "comment": general_text,
                    }
                )
                item_idx += 1

            enriched_annotations: list[dict] = []
            for ann in record.get("annotations") or []:
                item_id = f"{batch_id}.{item_idx}"
                item_idx += 1
                ann_copy = dict(ann)
                ann_copy["item_id"] = item_id
                ann_copy["batch_id"] = batch_id
                enriched_annotations.append(ann_copy)
                items.append(
                    {
                        "item_id": item_id,
                        "batch_id": batch_id,
                        "kind": ann_copy.get("kind", "element"),
                        "comment": ann_copy.get("comment", ""),
                        "quote": ann_copy.get("quote", ""),
                        "heading": ann_copy.get("heading", ""),
                        "selector": ann_copy.get("selector", ""),
                        "target_id": ann_copy.get("target_id", ""),
                        "html_snippet": ann_copy.get("html_snippet", ""),
                    }
                )

            record["batch_id"] = batch_id
            record["items"] = items
            record["annotations"] = enriched_annotations

            if record.get("kind") == "feedback" and record.get("choices"):
                enriched_choices: list[dict] = []
                for ch in record.get("choices") or []:
                    item_id = f"{batch_id}.{item_idx}"
                    item_idx += 1
                    ch_copy = dict(ch)
                    ch_copy["item_id"] = item_id
                    ch_copy["batch_id"] = batch_id
                    enriched_choices.append(ch_copy)
                    items.append(
                        {
                            "item_id": item_id,
                            "batch_id": batch_id,
                            "kind": "choice",
                            "comment": ch_copy.get("label", ""),
                            "heading": ch_copy.get("question", ""),
                            "value": ch_copy.get("value", ""),
                            "group": ch_copy.get("group", ""),
                            "target_id": ch_copy.get("target_id", ""),
                        }
                    )
                record["choices"] = enriched_choices
                record["items"] = items

            cursor = db.execute(
                "INSERT INTO history(path, session_id, payload, pending, daemon_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (*key, json.dumps(record, ensure_ascii=False), 1, daemon_id),
            )
            history_id = cursor.lastrowid
            record["id"] = history_id
            if items:
                db.executemany(
                    "INSERT INTO history_items(path, session_id, item_id, history_id, batch_id) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(*key, it["item_id"], history_id, batch_id) for it in items],
                )
        return record

    def entries(self, session: SessionState, *, pending: bool = False) -> list[dict]:
        condition = "pending" if pending else "visible"
        with self.connect() as db:
            rows = db.execute(
                f"SELECT id, payload FROM history WHERE path=? AND session_id=? AND {condition}=1 ORDER BY id",
                (str(session.file_path), session.session_id),
            )
            return [dict(json.loads(payload), id=row_id) for row_id, payload in rows]

    def pending_ids(self, session: SessionState) -> list[int]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id FROM history WHERE path=? AND session_id=? AND pending=1 ORDER BY id",
                (str(session.file_path), session.session_id),
            )
            return [row_id for (row_id,) in rows]

    def pending_events(
        self, session: SessionState, *, daemon_id: str
    ) -> list[PollEvent]:
        events: list[PollEvent] = []
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, payload, daemon_id FROM history "
                "WHERE path=? AND session_id=? AND pending=1 ORDER BY id",
                (str(session.file_path), session.session_id),
            )
            for row_id, raw_payload, row_daemon_id in rows:
                entry = json.loads(raw_payload)
                if entry["kind"] == "approved" and row_daemon_id == daemon_id:
                    events.append(
                        PollEvent(
                            event_type="approved",
                            history_id=row_id,
                            expired_approval=False,
                            revision=entry.get("revision"),
                            general_message=entry.get("general_message", ""),
                            annotations=entry.get("annotations", []),
                            choices=entry.get("choices", []),
                            ts=entry.get("ts", 0.0),
                            batch_id=entry.get("batch_id"),
                            items=entry.get("items", []),
                        )
                    )
                elif entry["kind"] == "approved":
                    # A previous daemon's approval cannot authorize work in this one.
                    events.append(
                        PollEvent(
                            event_type="feedback",
                            history_id=row_id,
                            expired_approval=True,
                            revision=entry.get("revision"),
                            general_message=entry.get("general_message", ""),
                            annotations=entry.get("annotations", []),
                            choices=[],
                            ts=entry.get("ts", 0.0),
                            batch_id=entry.get("batch_id"),
                            items=entry.get("items", []),
                        )
                    )
                else:
                    events.append(
                        PollEvent(
                            event_type="feedback",
                            history_id=row_id,
                            expired_approval=False,
                            revision=entry.get("revision"),
                            general_message=entry.get("general_message", ""),
                            annotations=entry.get("annotations", []),
                            choices=entry.get("choices", []),
                            ts=entry.get("ts", 0.0),
                            batch_id=entry.get("batch_id"),
                            items=entry.get("items", []),
                        )
                    )
        return events

    def expire_stale(self, session: SessionState, current_revision: str) -> list[int]:
        if not current_revision:
            return []
        key = (str(session.file_path), session.session_id)
        expired_ids: list[int] = []
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, payload FROM history "
                "WHERE path=? AND session_id=? AND pending=1 ORDER BY id",
                key,
            ).fetchall()
            stale_rows = []
            for row_id, raw_payload in rows:
                entry = json.loads(raw_payload)
                entry_revision = entry.get("revision")
                if entry_revision and entry_revision != current_revision:
                    entry["stale"] = True
                    stale_rows.append(
                        (json.dumps(entry, ensure_ascii=False), row_id)
                    )
            if not stale_rows:
                return []
            db.execute("BEGIN IMMEDIATE")
            for payload, row_id in stale_rows:
                cur = db.execute(
                    "UPDATE history SET pending=0, payload=? WHERE id=? AND pending=1",
                    (payload, row_id),
                )
                if cur.rowcount:
                    expired_ids.append(row_id)
        return expired_ids

    def replies(self, session: SessionState) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, history_id, batch_id, item_id, status, message, ts, changed_targets "
                "FROM item_replies WHERE path=? AND session_id=? ORDER BY id",
                (str(session.file_path), session.session_id),
            )
            for row_id, history_id, batch_id, item_id, status, message, ts, raw_targets in rows:
                try:
                    targets = json.loads(raw_targets or "[]")
                    if not isinstance(targets, list):
                        targets = []
                except json.JSONDecodeError:
                    targets = []
                grouped.setdefault(item_id, []).append(
                    {
                        "id": row_id,
                        "history_id": history_id,
                        "batch_id": batch_id,
                        "item_id": item_id,
                        "status": status,
                        "message": message,
                        "ts": ts,
                        "changed_targets": targets,
                    }
                )
        return grouped

    def add_reply(
        self,
        session: SessionState,
        *,
        item_id: str,
        message: str,
        status: str = "answered",
        changed_targets: list[str] | None = None,
        now: float | None = None,
    ) -> dict:
        target_id = _normalize_item_id(item_id)
        clean_message = message.strip()
        if not target_id:
            raise LookupError(f"Unknown item ID: {item_id}")
        if not clean_message:
            raise ValueError("Reply message cannot be empty")
        if status not in ("answered", "needs_clarification"):
            raise ValueError(f"Unsupported reply status: {status}")
        targets = _normalize_changed_targets(changed_targets)

        ts = time.time() if now is None else now
        key = (str(session.file_path), session.session_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT hi.history_id, hi.batch_id, h.payload "
                "FROM history_items hi "
                "JOIN history h ON h.id = hi.history_id "
                "WHERE hi.path=? AND hi.session_id=? AND hi.item_id=? AND h.visible=1",
                (*key, target_id),
            ).fetchone()
            if row is None:
                raise LookupError(f"Unknown item ID: {item_id}")
            matched_history_id, matched_batch_id, raw_payload = row
            if json.loads(raw_payload).get("stale"):
                raise ValueError(f"Item {target_id} belongs to a stale batch")

            prev = db.execute(
                "SELECT id, history_id, batch_id, item_id, status, message, ts, changed_targets "
                "FROM item_replies WHERE path=? AND session_id=? AND item_id=? "
                "ORDER BY id DESC LIMIT 1",
                (*key, target_id),
            ).fetchone()
            if prev is not None:
                try:
                    prev_targets = json.loads(prev[7] or "[]")
                    if not isinstance(prev_targets, list):
                        prev_targets = []
                except json.JSONDecodeError:
                    prev_targets = []
                if prev[4] == status and prev[5] == clean_message and prev_targets == targets:
                    return {
                        "id": prev[0],
                        "history_id": prev[1],
                        "batch_id": prev[2],
                        "item_id": prev[3],
                        "status": prev[4],
                        "message": prev[5],
                        "ts": prev[6],
                        "changed_targets": prev_targets,
                        "duplicate": True,
                    }

            cursor = db.execute(
                "INSERT INTO item_replies("
                "path, session_id, history_id, batch_id, item_id, status, message, ts, changed_targets"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    *key,
                    matched_history_id,
                    matched_batch_id,
                    target_id,
                    status,
                    clean_message,
                    ts,
                    json.dumps(targets, ensure_ascii=False),
                ),
            )
            return {
                "id": cursor.lastrowid,
                "history_id": matched_history_id,
                "batch_id": matched_batch_id,
                "item_id": target_id,
                "status": status,
                "message": clean_message,
                "ts": ts,
                "changed_targets": targets,
                "duplicate": False,
            }

    def delivered(self, events: list[PollEvent]) -> None:
        ids = [(event.history_id,) for event in events if event.history_id is not None]
        if not ids:
            return
        with self.connect() as db:
            db.executemany("UPDATE history SET pending=0 WHERE id=?", ids)

    def clear(
        self, session: SessionState, *, through: int | None = None
    ) -> tuple[int, int]:
        key = (str(session.file_path), session.session_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if through is None:
                last = db.execute(
                    "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name='history'), 0)"
                ).fetchone()[0]
                cleared_pending = db.execute(
                    "SELECT COUNT(*) FROM history WHERE path=? AND session_id=? AND pending=1",
                    key,
                ).fetchone()[0]
                db.execute("DELETE FROM history WHERE path=? AND session_id=?", key)
                db.execute("DELETE FROM item_replies WHERE path=? AND session_id=?", key)
                db.execute("DELETE FROM history_items WHERE path=? AND session_id=?", key)
                return last, cleared_pending

            limit = max(0, int(through))
            cleared_pending = db.execute(
                "SELECT COUNT(*) FROM history "
                "WHERE path=? AND session_id=? AND pending=1 AND id<=?",
                (*key, limit),
            ).fetchone()[0]
            db.execute(
                "DELETE FROM history WHERE path=? AND session_id=? AND id<=?",
                (*key, limit),
            )
            db.execute(
                "DELETE FROM item_replies WHERE path=? AND session_id=? AND history_id<=?",
                (*key, limit),
            )
            db.execute(
                "DELETE FROM history_items WHERE path=? AND session_id=? AND history_id<=?",
                (*key, limit),
            )
            return limit, cleared_pending

    def link_dialog(
        self,
        session: SessionState,
        *,
        project: str,
        tool: str,
        conversation_id: str,
        now: float | None = None,
    ) -> dict:
        ts = time.time() if now is None else now
        clean_project = project.strip()
        clean_conv = conversation_id.strip()
        path_str = str(session.file_path)
        sid = session.session_id
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id, project, is_creator, created_at FROM report_dialogs "
                "WHERE path=? AND session_id=? AND tool=? AND conversation_id=?",
                (path_str, sid, tool, clean_conv),
            ).fetchone()
            if existing is not None:
                row_id, prev_project, is_creator, created_at = existing
                next_project = prev_project or clean_project
                db.execute(
                    "UPDATE report_dialogs SET project=?, last_opened_at=? WHERE id=?",
                    (next_project, ts, row_id),
                )
                return {
                    "id": row_id,
                    "path": path_str,
                    "session_id": sid,
                    "project": next_project,
                    "tool": tool,
                    "conversation_id": clean_conv,
                    "is_creator": bool(is_creator),
                    "created_at": created_at,
                    "last_opened_at": ts,
                }

            has_any = db.execute(
                "SELECT EXISTS(SELECT 1 FROM report_dialogs WHERE path=? AND session_id=?)",
                (path_str, sid),
            ).fetchone()[0]
            is_creator = 0 if has_any else 1
            cursor = db.execute(
                "INSERT INTO report_dialogs("
                "path, session_id, project, tool, conversation_id, "
                "is_creator, created_at, last_opened_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (path_str, sid, clean_project, tool, clean_conv, is_creator, ts, ts),
            )
            return {
                "id": cursor.lastrowid,
                "path": path_str,
                "session_id": sid,
                "project": clean_project,
                "tool": tool,
                "conversation_id": clean_conv,
                "is_creator": bool(is_creator),
                "created_at": ts,
                "last_opened_at": ts,
            }

    def dialogs(self, session: SessionState) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, path, session_id, project, tool, conversation_id, "
                "is_creator, created_at, last_opened_at "
                "FROM report_dialogs WHERE path=? AND session_id=? "
                "ORDER BY is_creator DESC, last_opened_at DESC, id DESC",
                (str(session.file_path), session.session_id),
            ).fetchall()
        return [
            {
                "id": row_id,
                "path": path_str,
                "session_id": sid,
                "project": project,
                "tool": tool,
                "conversation_id": conv_id,
                "is_creator": bool(is_creator),
                "created_at": created_at,
                "last_opened_at": last_opened_at,
            }
            for (
                row_id,
                path_str,
                sid,
                project,
                tool,
                conv_id,
                is_creator,
                created_at,
                last_opened_at,
            ) in rows
        ]

    def register_report(
        self,
        session: SessionState,
        *,
        title: str,
        project: str,
        now: float | None = None,
    ) -> dict:
        ts = time.time() if now is None else now
        clean_title = title.strip()
        clean_project = project.strip()
        path_str = str(session.file_path)
        sid = session.session_id
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT id, title, project, created_at FROM reports "
                "WHERE path=? AND session_id=?",
                (path_str, sid),
            ).fetchone()
            if existing is not None:
                row_id, prev_title, prev_project, created_at = existing
                next_title = clean_title or prev_title
                next_project = prev_project or clean_project
                db.execute(
                    "UPDATE reports SET title=?, project=?, last_opened_at=? WHERE id=?",
                    (next_title, next_project, ts, row_id),
                )
                return {
                    "id": row_id,
                    "path": path_str,
                    "session_id": sid,
                    "title": next_title,
                    "project": next_project,
                    "created_at": created_at,
                    "last_opened_at": ts,
                }

            cursor = db.execute(
                "INSERT INTO reports("
                "path, session_id, title, project, created_at, last_opened_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                (path_str, sid, clean_title, clean_project, ts, ts),
            )
            return {
                "id": cursor.lastrowid,
                "path": path_str,
                "session_id": sid,
                "title": clean_title,
                "project": clean_project,
                "created_at": ts,
                "last_opened_at": ts,
            }

    def list_reports(
        self,
        *,
        project: str | None = None,
        query: str | None = None,
        limit: int | None = 50,
    ) -> list[dict]:
        clean_project = (project or "").strip()
        needle = (query or "").strip().casefold()
        cap = None if limit is None else max(0, int(limit))
        if cap == 0:
            return []
        with self.connect() as db:
            sql = (
                "SELECT id, path, session_id, title, project, created_at, last_opened_at "
                "FROM reports"
            )
            params: list[object] = []
            if clean_project:
                sql += " WHERE project=?"
                params.append(clean_project)
            sql += " ORDER BY last_opened_at DESC, id DESC"
            if not needle and cap is not None:
                sql += " LIMIT ?"
                params.append(cap)

            cursor = db.execute(sql, params)
            matched = []
            for row in cursor:
                row_id, path_str, sid, title, row_project, created_at, last_opened_at = row
                if needle and not (
                    needle in title.casefold()
                    or needle in path_str.casefold()
                    or needle in row_project.casefold()
                ):
                    continue
                matched.append(
                    (row_id, path_str, sid, title, row_project, created_at, last_opened_at)
                )
                if cap is not None and len(matched) >= cap:
                    break

            dialogs_by_key: dict[tuple[str, str], list[dict]] = {}
            if matched:
                sids = list(dict.fromkeys(row[2] for row in matched))
                for offset in range(0, len(sids), 500):
                    chunk = sids[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    dialog_rows = db.execute(
                        "SELECT id, path, session_id, project, tool, conversation_id, "
                        "is_creator, created_at, last_opened_at "
                        f"FROM report_dialogs WHERE session_id IN ({placeholders}) "
                        "ORDER BY is_creator DESC, last_opened_at DESC, id DESC",
                        chunk,
                    ).fetchall()
                    for (
                        d_id,
                        d_path,
                        d_sid,
                        d_project,
                        d_tool,
                        d_conv,
                        d_creator,
                        d_created,
                        d_opened,
                    ) in dialog_rows:
                        dialogs_by_key.setdefault((d_path, d_sid), []).append(
                            {
                                "id": d_id,
                                "path": d_path,
                                "session_id": d_sid,
                                "project": d_project,
                                "tool": d_tool,
                                "conversation_id": d_conv,
                                "is_creator": bool(d_creator),
                                "created_at": d_created,
                                "last_opened_at": d_opened,
                            }
                        )

        results: list[dict] = []
        for row_id, path_str, sid, title, row_project, created_at, last_opened_at in matched:
            linked = dialogs_by_key.get((path_str, sid), [])
            results.append(
                {
                    "id": row_id,
                    "path": path_str,
                    "session_id": sid,
                    "title": title,
                    "project": row_project,
                    "created_at": created_at,
                    "last_opened_at": last_opened_at,
                    "dialogs": linked,
                    "tool": linked[0]["tool"] if linked else None,
                    "exists": _path_is_file(path_str),
                }
            )
        return results
