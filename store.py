"""Thread-safe SQLite topic and turn store for Auto-Topics."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def _blend_centroid(
    old: Optional[list[float]], count: int, new_vec: list[float]
) -> list[float]:
    if not old or len(old) != len(new_vec) or count <= 0:
        return _normalize(list(new_vec))
    weight_old = min(count, 12)
    blended = [(o * weight_old + n) / (weight_old + 1) for o, n in zip(old, new_vec)]
    return _normalize(blended)


def format_age(ts: float, now: Optional[float] = None) -> str:
    """Human-readable relative age like 'just now', '12m ago', '3d ago'."""
    now = time.time() if now is None else now
    delta = max(0.0, now - ts)
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


@dataclass
class Topic:
    id: str
    title: str
    summary: str
    centroid: Optional[list[float]]
    turn_count: int
    created_at: float
    updated_at: float
    archived: bool = False
    session_id: Optional[str] = None


@dataclass
class TurnRecord:
    id: int
    topic_id: str
    session_id: str
    user_text: str
    assistant_text: str
    messages: list[dict[str, Any]]
    embedding: Optional[list[float]]
    created_at: float


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS topics (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    centroid_json TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    session_id TEXT
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    user_text TEXT NOT NULL DEFAULT '',
    assistant_text TEXT NOT NULL DEFAULT '',
    messages_json TEXT NOT NULL DEFAULT '[]',
    embedding_json TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_turns_topic_id ON turns(topic_id, id);
CREATE INDEX IF NOT EXISTS idx_topics_updated ON topics(archived, updated_at DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class TopicStore:
    """Durable SQLite store for topics, turns, centroids, and plugin settings."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(topics)").fetchall()
            }
            if "session_id" not in cols:
                conn.execute("ALTER TABLE topics ADD COLUMN session_id TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_topics_session_id ON topics(session_id)"
            )
            backfilled = conn.execute(
                "SELECT value FROM settings WHERE key = 'session_id_backfilled_v1'"
            ).fetchone()
            if not backfilled:
                topic_rows = conn.execute(
                    "SELECT id, session_id FROM topics WHERE archived = 0 "
                    "ORDER BY turn_count DESC, updated_at DESC"
                ).fetchall()
                claimed: set[str] = {
                    str(r["session_id"]).strip()
                    for r in topic_rows
                    if r["session_id"] and str(r["session_id"]).strip()
                }
                for r in topic_rows:
                    if r["session_id"] and str(r["session_id"]).strip():
                        continue
                    turn_row = conn.execute(
                        "SELECT session_id FROM turns "
                        "WHERE topic_id = ? AND session_id != '' "
                        "ORDER BY id DESC LIMIT 1",
                        (r["id"],),
                    ).fetchone()
                    cand = str(turn_row["session_id"]).strip() if turn_row else ""
                    if cand and cand not in claimed:
                        conn.execute(
                            "UPDATE topics SET session_id = ? WHERE id = ?",
                            (cand, r["id"]),
                        )
                        claimed.add(cand)
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES('session_id_backfilled_v1', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = '1'"
                )

    # -- Settings ------------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_mode(self) -> str:
        mode = self.get_setting("mode", "hybrid").lower()
        return mode if mode in {"hybrid", "llm", "off"} else "hybrid"

    def set_mode(self, mode: str) -> None:
        if mode not in {"hybrid", "llm", "off"}:
            raise ValueError(f"Unsupported mode: {mode}")
        self.set_setting("mode", mode)

    def is_verbose(self) -> bool:
        return self.get_setting("verbose_badge", "0") == "1"

    def set_verbose(self, enabled: bool) -> None:
        self.set_setting("verbose_badge", "1" if enabled else "0")

    def get_pinned_topic_id(self) -> Optional[str]:
        val = self.get_setting("pinned_topic_id", "")
        return val or None

    def set_pinned_topic_id(self, topic_id: Optional[str]) -> None:
        self.set_setting("pinned_topic_id", topic_id or "")

    def get_active_topic_id(self) -> Optional[str]:
        val = self.get_setting("active_topic_id", "")
        return val or None

    def set_active_topic_id(self, topic_id: Optional[str]) -> None:
        prev = self.get_active_topic_id()
        if prev and prev != topic_id:
            self.set_setting("previous_topic_id", prev)
        self.set_setting("active_topic_id", topic_id or "")

    def get_previous_topic_id(self) -> Optional[str]:
        val = self.get_setting("previous_topic_id", "")
        return val or None

    # -- Topics --------------------------------------------------------------

    @staticmethod
    def _row_to_topic(row: sqlite3.Row) -> Topic:
        centroid = json.loads(row["centroid_json"]) if row["centroid_json"] else None
        raw_sid = row["session_id"] if "session_id" in row.keys() else None
        session_id = str(raw_sid).strip() if raw_sid else None
        return Topic(
            id=row["id"],
            title=row["title"],
            summary=row["summary"],
            centroid=centroid,
            turn_count=int(row["turn_count"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            archived=bool(row["archived"]),
            session_id=session_id or None,
        )

    def create_topic(
        self,
        title: str,
        *,
        summary: str = "",
        centroid: Optional[list[float]] = None,
        session_id: Optional[str] = None,
    ) -> Topic:
        now = time.time()
        topic_id = f"t_{uuid.uuid4().hex[:8]}"
        norm_centroid = _normalize(centroid) if centroid else None
        clean_sid = (session_id or "").strip() or None
        with self._lock, self._connect() as conn:
            if clean_sid:
                conn.execute(
                    "UPDATE topics SET session_id = NULL WHERE session_id = ?",
                    (clean_sid,),
                )
            conn.execute(
                "INSERT INTO topics(id, title, summary, centroid_json, turn_count, created_at, updated_at, archived, session_id) "
                "VALUES(?, ?, ?, ?, 0, ?, ?, 0, ?)",
                (
                    topic_id,
                    title.strip() or "Untitled Topic",
                    summary.strip(),
                    json.dumps(norm_centroid) if norm_centroid else None,
                    now,
                    now,
                    clean_sid,
                ),
            )
        return Topic(
            id=topic_id,
            title=title.strip() or "Untitled Topic",
            summary=summary.strip(),
            centroid=norm_centroid,
            turn_count=0,
            created_at=now,
            updated_at=now,
            archived=False,
            session_id=clean_sid,
        )

    def get_topic(self, topic_id: str) -> Optional[Topic]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM topics WHERE id = ?", (topic_id,)
            ).fetchone()
            return self._row_to_topic(row) if row else None

    def get_topic_by_session(self, session_id: str) -> Optional[Topic]:
        clean = (session_id or "").strip()
        if not clean:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM topics WHERE session_id = ? AND archived = 0 "
                "ORDER BY updated_at DESC LIMIT 1",
                (clean,),
            ).fetchone()
            return self._row_to_topic(row) if row else None

    def bind_topic_session(self, topic_id: str, session_id: str) -> Optional[Topic]:
        clean_tid = (topic_id or "").strip()
        clean_sid = (session_id or "").strip()
        if not clean_tid or not clean_sid:
            return None
        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT id FROM topics WHERE id = ?", (clean_tid,)
            ).fetchone()
            if not exists:
                return None
            conn.execute(
                "UPDATE topics SET session_id = NULL WHERE session_id = ? AND id != ?",
                (clean_sid, clean_tid),
            )
            conn.execute(
                "UPDATE topics SET session_id = ?, updated_at = ? WHERE id = ?",
                (clean_sid, time.time(), clean_tid),
            )
        return self.get_topic(clean_tid)

    def clear_topic_session(self, topic_id: str) -> None:
        clean_tid = (topic_id or "").strip()
        if not clean_tid:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE topics SET session_id = NULL WHERE id = ?", (clean_tid,)
            )

    def session_has_other_topics(self, session_id: str, topic_id: str) -> bool:
        """True if `turns` records another topic inside `session_id`, or if `topic_id` has turns from another session."""
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            return True
        with self._lock, self._connect() as conn:
            other_topic = conn.execute(
                "SELECT 1 FROM turns WHERE session_id = ? AND topic_id != ? LIMIT 1",
                (clean_sid, topic_id),
            ).fetchone()
            if other_topic is not None:
                return True
            other_session = conn.execute(
                "SELECT 1 FROM turns WHERE topic_id = ? AND session_id != '' AND session_id != ? LIMIT 1",
                (topic_id, clean_sid),
            ).fetchone()
            return other_session is not None

    def list_topics(self, *, include_archived: bool = False, limit: int = 100) -> list[Topic]:
        with self._lock, self._connect() as conn:
            if include_archived:
                rows = conn.execute(
                    "SELECT * FROM topics ORDER BY updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM topics WHERE archived = 0 ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_topic(r) for r in rows]

    def resolve_topic_ref(self, ref: str) -> Optional[Topic]:
        """Resolve a topic by 1-based list index, exact id, or case-insensitive title match."""
        ref = (ref or "").strip()
        if not ref:
            return None
        topics = self.list_topics(limit=200)
        if ref.isdigit():
            idx = int(ref) - 1
            if 0 <= idx < len(topics):
                return topics[idx]
            return None
        lower = ref.lower()
        for t in topics:
            if t.id.lower() == lower or t.title.lower() == lower:
                return t
        for t in topics:
            if lower in t.title.lower():
                return t
        return None

    def rename_topic(self, topic_id: str, new_title: str) -> Optional[Topic]:
        clean = new_title.strip()
        if not clean:
            return None
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE topics SET title = ?, updated_at = ? WHERE id = ?",
                (clean, time.time(), topic_id),
            )
            if cur.rowcount == 0:
                return None
        return self.get_topic(topic_id)

    def update_topic_summary(self, topic_id: str, summary: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE topics SET summary = ? WHERE id = ?",
                (summary.strip()[:280], topic_id),
            )

    def delete_topic(self, topic_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
            if cur.rowcount == 0:
                return False
        if self.get_active_topic_id() == topic_id:
            self.set_active_topic_id(None)
        if self.get_pinned_topic_id() == topic_id:
            self.set_pinned_topic_id(None)
        return True

    # -- Turns ---------------------------------------------------------------

    def append_turn(
        self,
        topic_id: str,
        *,
        session_id: str,
        user_text: str,
        assistant_text: str,
        messages: list[dict[str, Any]],
        embedding: Optional[list[float]] = None,
    ) -> TurnRecord:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT centroid_json, turn_count, summary FROM topics WHERE id = ?",
                (topic_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown topic_id: {topic_id}")
            old_centroid = json.loads(row["centroid_json"]) if row["centroid_json"] else None
            old_count = int(row["turn_count"])
            new_centroid = (
                _blend_centroid(old_centroid, old_count, embedding)
                if embedding
                else old_centroid
            )
            summary = row["summary"] or (user_text.strip().replace("\n", " ")[:180])
            cur = conn.execute(
                "INSERT INTO turns(topic_id, session_id, user_text, assistant_text, messages_json, embedding_json, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    topic_id,
                    session_id,
                    user_text,
                    assistant_text,
                    json.dumps(messages, ensure_ascii=False),
                    json.dumps(embedding) if embedding else None,
                    now,
                ),
            )
            turn_id = int(cur.lastrowid or 0)
            conn.execute(
                "UPDATE topics SET centroid_json = ?, turn_count = turn_count + 1, "
                "summary = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(new_centroid) if new_centroid else None,
                    summary,
                    now,
                    topic_id,
                ),
            )
        return TurnRecord(
            id=turn_id,
            topic_id=topic_id,
            session_id=session_id,
            user_text=user_text,
            assistant_text=assistant_text,
            messages=messages,
            embedding=embedding,
            created_at=now,
        )

    def list_topic_turns(self, topic_id: str, *, limit: int = 100) -> list[TurnRecord]:
        """Return chronological TurnRecords for a topic (up to the most recent `limit` turns)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM turns WHERE topic_id = ? ORDER BY id DESC LIMIT ?",
                (topic_id, limit),
            ).fetchall()
        out: list[TurnRecord] = []
        for row in reversed(rows):
            try:
                msgs = json.loads(row["messages_json"])
            except Exception:
                msgs = []
            out.append(
                TurnRecord(
                    id=int(row["id"]),
                    topic_id=row["topic_id"],
                    session_id=row["session_id"],
                    user_text=row["user_text"],
                    assistant_text=row["assistant_text"],
                    messages=msgs if isinstance(msgs, list) else [],
                    embedding=None,
                    created_at=float(row["created_at"]),
                )
            )
        return out

    def get_topic_messages(self, topic_id: str, *, max_turns: int = 24) -> list[dict[str, Any]]:
        """Return flattened OpenAI-format messages for the most recent turns in a topic."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT messages_json FROM turns WHERE topic_id = ? ORDER BY id DESC LIMIT ?",
                (topic_id, max_turns),
            ).fetchall()
        messages: list[dict[str, Any]] = []
        for row in reversed(rows):
            try:
                turn_msgs = json.loads(row["messages_json"])
                if isinstance(turn_msgs, list):
                    messages.extend(m for m in turn_msgs if isinstance(m, dict))
            except Exception:
                continue
        return messages

    def get_last_turn(self, session_id: Optional[str] = None) -> Optional[TurnRecord]:
        with self._lock, self._connect() as conn:
            if session_id:
                row = conn.execute(
                    "SELECT * FROM turns WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM turns ORDER BY id DESC LIMIT 1"
                ).fetchone()
            if not row:
                return None
            return TurnRecord(
                id=int(row["id"]),
                topic_id=row["topic_id"],
                session_id=row["session_id"],
                user_text=row["user_text"],
                assistant_text=row["assistant_text"],
                messages=json.loads(row["messages_json"]),
                embedding=json.loads(row["embedding_json"]) if row["embedding_json"] else None,
                created_at=float(row["created_at"]),
            )

    def _recompute_topic_stats(self, conn: sqlite3.Connection, topic_id: str) -> None:
        rows = conn.execute(
            "SELECT embedding_json, created_at FROM turns WHERE topic_id = ? ORDER BY id ASC",
            (topic_id,),
        ).fetchall()
        count = len(rows)
        centroid: Optional[list[float]] = None
        seen = 0
        for r in rows:
            if r["embedding_json"]:
                vec = json.loads(r["embedding_json"])
                centroid = _blend_centroid(centroid, seen, vec)
                seen += 1
        updated_at = float(rows[-1]["created_at"]) if rows else time.time()
        conn.execute(
            "UPDATE topics SET centroid_json = ?, turn_count = ?, updated_at = ? WHERE id = ?",
            (json.dumps(centroid) if centroid else None, count, updated_at, topic_id),
        )

    def move_turn(self, turn_id: int, target_topic_id: str) -> Optional[tuple[str, str]]:
        """Move a single turn to target_topic_id and recompute both topic centroids."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT topic_id FROM turns WHERE id = ?", (turn_id,)
            ).fetchone()
            if not row:
                return None
            src_topic_id = row["topic_id"]
            if src_topic_id == target_topic_id:
                return (src_topic_id, target_topic_id)
            target = conn.execute(
                "SELECT id FROM topics WHERE id = ?", (target_topic_id,)
            ).fetchone()
            if not target:
                return None
            conn.execute(
                "UPDATE turns SET topic_id = ? WHERE id = ?", (target_topic_id, turn_id)
            )
            self._recompute_topic_stats(conn, src_topic_id)
            self._recompute_topic_stats(conn, target_topic_id)
        self.set_active_topic_id(target_topic_id)
        return (src_topic_id, target_topic_id)

    def merge_topics(self, src_topic_id: str, dst_topic_id: str) -> bool:
        """Move all turns from src into dst and delete src."""
        if src_topic_id == dst_topic_id:
            return False
        with self._lock, self._connect() as conn:
            src = conn.execute("SELECT id, session_id FROM topics WHERE id = ?", (src_topic_id,)).fetchone()
            dst = conn.execute("SELECT id, session_id FROM topics WHERE id = ?", (dst_topic_id,)).fetchone()
            if not src or not dst:
                return False
            conn.execute(
                "UPDATE turns SET topic_id = ? WHERE topic_id = ?",
                (dst_topic_id, src_topic_id),
            )
            if not dst["session_id"] and src["session_id"]:
                conn.execute(
                    "UPDATE topics SET session_id = NULL WHERE id = ?",
                    (src_topic_id,),
                )
                conn.execute(
                    "UPDATE topics SET session_id = ? WHERE id = ?",
                    (src["session_id"], dst_topic_id),
                )
            self._recompute_topic_stats(conn, dst_topic_id)
            conn.execute("DELETE FROM topics WHERE id = ?", (src_topic_id,))
        if self.get_active_topic_id() == src_topic_id:
            self.set_active_topic_id(dst_topic_id)
        if self.get_pinned_topic_id() == src_topic_id:
            self.set_pinned_topic_id(dst_topic_id)
        return True

    def rank_topics_by_embedding(
        self, query_vec: list[float], *, limit: int = 8
    ) -> list[tuple[Topic, float]]:
        """Score all active topics by cosine similarity against their centroid."""
        topics = self.list_topics(limit=500)
        scored: list[tuple[Topic, float]] = []
        for topic in topics:
            if topic.centroid:
                score = _cosine(query_vec, topic.centroid)
                scored.append((topic, score))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]
