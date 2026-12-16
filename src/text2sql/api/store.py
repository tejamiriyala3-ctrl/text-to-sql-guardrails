"""History and feedback store (SQLite, standard library).

Deliberately NOT the shop database: the shop is read through the sandbox role and the application
never needs to write to it. Every row belongs to a session; every read here takes the session id, so
one session can never read another's queries (there is no 'list everything' method that the API
exposes; `all_feedback` exists for the offline export script only).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS queries (
    query_id      TEXT PRIMARY KEY,
    session_id    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    kind          TEXT NOT NULL,          -- 'query' (a question) or 'sql' (edited SQL)
    question      TEXT,
    outcome       TEXT NOT NULL,
    source        TEXT NOT NULL,
    response_json TEXT NOT NULL,
    verdict       TEXT,                   -- 'correct' | 'incorrect', set by feedback
    comment       TEXT,
    corrected_sql TEXT,
    feedback_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_queries_session ON queries (session_id, created_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HistoryStore:
    def __init__(self, path: str | Path = "data/app.db"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)

    # ------------------------------------------------------------------ writes
    def add(self, session_id: str, kind: str, question: str | None, response: dict[str, Any]) -> str:
        query_id = uuid.uuid4().hex[:16]
        with self._lock:
            self._db.execute(
                "INSERT INTO queries (query_id, session_id, created_at, kind, question, outcome, source, response_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (query_id, session_id, _now(), kind, question, response.get("outcome", ""), response.get("source", "model"),
                 json.dumps(response, allow_nan=False)))
            self._db.commit()
        return query_id

    def set_feedback(self, session_id: str, query_id: str, verdict: str, comment: str | None, corrected_sql: str | None) -> bool:
        with self._lock:
            cur = self._db.execute(
                "UPDATE queries SET verdict = ?, comment = ?, corrected_sql = ?, feedback_at = ? "
                "WHERE query_id = ? AND session_id = ?", (verdict, comment, corrected_sql, _now(), query_id, session_id))
            self._db.commit()
            return cur.rowcount == 1

    # ------------------------------------------------------------------ reads (always scoped to a session)
    def get(self, session_id: str, query_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM queries WHERE query_id = ? AND session_id = ?", (query_id, session_id)).fetchone()
        return self._full(row) if row else None

    def list(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM queries WHERE session_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (session_id, max(1, min(limit, 200)))).fetchall()
        out = []
        for r in rows:
            resp = json.loads(r["response_json"])
            conf = resp.get("confidence") or {}
            out.append({"query_id": r["query_id"], "created_at": r["created_at"], "kind": r["kind"], "question": r["question"],
                        "outcome": r["outcome"], "source": r["source"], "row_count": resp.get("row_count", 0),
                        "confidence_band": conf.get("band"), "verdict": r["verdict"]})
        return out

    @staticmethod
    def _full(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["response"] = json.loads(d.pop("response_json"))
        return d

    # ------------------------------------------------------------------ offline export only
    def all_feedback(self) -> list[dict[str, Any]]:
        """Every query that has feedback, across sessions. For scripts/export_feedback.py; the API never calls it."""
        with self._lock:
            rows = self._db.execute("SELECT * FROM queries WHERE verdict IS NOT NULL ORDER BY feedback_at").fetchall()
        return [self._full(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._db.close()
