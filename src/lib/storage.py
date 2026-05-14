"""
storage.py — SQLite log of decisions + feedback.

This is the substrate the feedback button needs. Every classification
writes a `decisions` row; clicking "wrong folder, move to X" in the web
UI writes a `feedback` row keyed to that decision. The feedback table
becomes your training-data set for future prompt tuning or fine-tuning.

Per-mailbox by row, not per-mailbox by file — one SQLite file for the
whole service, queried with a `WHERE mailbox = ?` filter. Simpler to
back up.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


DEFAULT_DB_PATH = Path(os.getenv("FEEDBACK_DB_PATH", "/data/email-classifier.db"))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    mailbox         TEXT NOT NULL,
    uid             TEXT,
    message_id      TEXT,
    sender          TEXT,
    subject         TEXT,
    body_preview    TEXT,
    src_folder      TEXT,
    verdict_folder  TEXT NOT NULL,
    retrieved       TEXT,
    llm_raw         TEXT,
    moved           INTEGER NOT NULL DEFAULT 0,
    move_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_mailbox_created
    ON decisions(mailbox, created_at DESC);

CREATE TABLE IF NOT EXISTS feedback (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    decision_id     TEXT NOT NULL REFERENCES decisions(id),
    correct         INTEGER NOT NULL,         -- 1 = right folder, 0 = wrong
    suggested       TEXT,                     -- correct folder if wrong, else NULL
    note            TEXT                      -- optional free text
);
CREATE INDEX IF NOT EXISTS idx_feedback_decision ON feedback(decision_id);
"""


@dataclass
class Decision:
    id: str
    created_at: str
    mailbox: str
    uid: str | None
    message_id: str | None
    sender: str | None
    subject: str | None
    body_preview: str | None
    src_folder: str | None
    verdict_folder: str
    retrieved: str | None
    llm_raw: str | None
    moved: bool
    move_error: str | None


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(_SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        # SQLite handles concurrent reads natively; serialize writes via our
        # own lock so we don't have to fight WAL retries.
        with self._lock:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.row_factory = sqlite3.Row
            try:
                yield conn
            finally:
                conn.close()

    # --- writes -------------------------------------------------------------

    def insert_decision(
        self,
        *,
        mailbox: str,
        uid: str | None,
        message_id: str | None,
        sender: str | None,
        subject: str | None,
        body_preview: str | None,
        src_folder: str | None,
        verdict_folder: str,
        retrieved: list[str] | None,
        llm_raw: str | None,
        moved: bool,
        move_error: str | None,
    ) -> str:
        did = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                """INSERT INTO decisions
                    (id, created_at, mailbox, uid, message_id, sender, subject, body_preview,
                     src_folder, verdict_folder, retrieved, llm_raw, moved, move_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    did, now, mailbox, uid, message_id, sender, subject, body_preview,
                    src_folder, verdict_folder,
                    ",".join(retrieved) if retrieved else None,
                    llm_raw,
                    1 if moved else 0,
                    move_error,
                ),
            )
        return did

    def record_feedback(
        self,
        *,
        decision_id: str,
        correct: bool,
        suggested: str | None,
        note: str | None,
    ) -> str:
        fid = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                """INSERT INTO feedback (id, created_at, decision_id, correct, suggested, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (fid, now, decision_id, 1 if correct else 0, suggested, note),
            )
        return fid

    # --- reads --------------------------------------------------------------

    def get_decision(self, decision_id: str) -> Decision | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        return _row_to_decision(row) if row else None

    def recent_decisions(self, mailbox: str | None = None, limit: int = 100) -> list[Decision]:
        with self._conn() as c:
            if mailbox:
                rows = c.execute(
                    "SELECT * FROM decisions WHERE mailbox = ? ORDER BY created_at DESC LIMIT ?",
                    (mailbox, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM decisions ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [_row_to_decision(r) for r in rows]

    def feedback_for(self, decision_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM feedback WHERE decision_id = ? ORDER BY created_at ASC",
                (decision_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def feedback_export(self, mailbox: str | None = None) -> list[dict]:
        """Joined view: every feedback row alongside the original email
        context. This is the dataset you'd hand to a fine-tune or use to
        regenerate a few-shot block in the system prompt."""
        sql = """
            SELECT
                d.mailbox, d.sender, d.subject, d.body_preview,
                d.verdict_folder AS model_choice,
                f.correct, f.suggested, f.note,
                f.created_at
            FROM feedback f
            JOIN decisions d ON d.id = f.decision_id
        """
        args: tuple = ()
        if mailbox:
            sql += " WHERE d.mailbox = ?"
            args = (mailbox,)
        sql += " ORDER BY f.created_at DESC"
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [dict(r) for r in rows]


def _row_to_decision(r: sqlite3.Row) -> Decision:
    return Decision(
        id=r["id"],
        created_at=r["created_at"],
        mailbox=r["mailbox"],
        uid=r["uid"],
        message_id=r["message_id"],
        sender=r["sender"],
        subject=r["subject"],
        body_preview=r["body_preview"],
        src_folder=r["src_folder"],
        verdict_folder=r["verdict_folder"],
        retrieved=r["retrieved"],
        llm_raw=r["llm_raw"],
        moved=bool(r["moved"]),
        move_error=r["move_error"],
    )
