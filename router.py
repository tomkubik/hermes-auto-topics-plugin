"""3-tier topic router: local heuristics -> CPU ONNX embeddings -> ctx.llm tie-breaker."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .embeddings import LocalEmbedder
from .store import Topic, TopicStore, format_age

logger = logging.getLogger("hermes.plugins.auto_topics")

AUX_TASK_KEY = "auto_topics_router"

STICKY_WINDOW_SECONDS = 300.0  # 5 minutes
HIGH_MATCH_THRESHOLD = 0.72
NEW_TOPIC_THRESHOLD = 0.56
MARGIN_THRESHOLD = 0.06
FALLBACK_MATCH_THRESHOLD = 0.66

_SYSTEM_BANNER_RE = re.compile(r"^\s*\[System:[^\]]*\]\s*", re.IGNORECASE)
_INTERNAL_REVIEW_RE = re.compile(
    r"^\s*Review the conversation above and\s+(update|consider saving)\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "currently", "did", "do", "does", "for", "from", "get",
    "got", "had", "has", "have", "help", "here", "hey", "hi", "hello", "how",
    "i", "if", "in", "into", "is", "it", "its", "just", "let", "like", "me",
    "my", "of", "on", "or", "our", "out", "please", "really", "should", "so",
    "some", "still", "tell", "that", "the", "their", "them", "then", "there",
    "these", "they", "this", "to", "us", "was", "we", "what", "when", "where",
    "which", "who", "why", "will", "with", "would", "you", "your",
})

_ACRONYMS = frozenset({
    "ai", "api", "cli", "cpu", "css", "db", "dns", "dom", "gif", "git", "gpu",
    "html", "http", "https", "id", "ip", "js", "json", "lan", "llm", "mcp",
    "nfd", "onnx", "os", "pc", "pci", "pcie", "pdf", "pr", "rpc", "sql",
    "ssh", "ssl", "sudo", "ui", "uki", "ulp", "url", "usb", "ux", "vlan",
    "vpn", "wifi", "ws", "yaml",
})

_CONTINUATION_RE = re.compile(
    r"^(yes|no|yep|nope|yeah|nah|ok|okay|sure|thanks|thank you|cool|nice|great|got it|"
    r"continue|go ahead|do it|proceed|try again|"
    r"make it|change it|fix it|run it|show me|explain that|"
    r"why|how|really|same|more|next|done|lgtm|perfect)\b",
    re.IGNORECASE,
)

_ROUTING_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["continue", "switch", "new"],
        },
        "topic_id": {
            "type": "string",
            "description": "Existing topic id when action is continue or switch; empty string when new.",
        },
        "title": {
            "type": "string",
            "description": (
                "Crisp 2-4 word Title Case header when action is new "
                "(e.g. 'Intel Ethernet Fix', 'Omarchy Typo Search'); empty string otherwise."
            ),
        },
    },
    "required": ["action", "topic_id", "title"],
    "additionalProperties": False,
}


@dataclass
class RoutingDecision:
    action: str  # "continue" | "switch" | "new" | "pinned" | "passthrough"
    topic_id: str
    topic_title: str
    previous_topic_id: Optional[str]
    turn_count: int
    last_active_age: str
    method: str  # "pinned" | "heuristic" | "embedding" | "llm" | "bootstrap" | "off"
    score: float = 0.0
    embedding: Optional[list[float]] = None
    session_id: Optional[str] = None


def inspect_hermes_sessions(
    hermes_home: Optional[Path], session_ids: set[str]
) -> tuple[Optional[dict[str, str]], set[str], dict[str, int]]:
    """Inspect ~/.hermes/state.db for live, non-archived, non-hidden sessions.

    Returns ``(live_tip_map, hidden_or_special_ids, message_counts)``.
    ``live_tip_map`` is ``None`` when ``state.db`` does not exist (e.g. unit tests
    without a full Hermes home), so callers only prune stale bindings when a real
    ``state.db`` is present.
    """
    clean_ids = {s.strip() for s in session_ids if s and s.strip()}
    if hermes_home is None:
        return None, set(), {}
    db_path = Path(hermes_home) / "state.db"
    if not db_path.exists():
        return None, set(), {}
    live_map: dict[str, str] = {}
    special_ids: set[str] = set()
    msg_counts: dict[str, int] = {}
    try:
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            conn.row_factory = sqlite3.Row
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "sessions" not in tables:
                return None, set(), {}
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            has_hidden = "hidden" in cols
            has_archived = "archived" in cols
            has_parent = "parent_session_id" in cols
            has_msg_count = "message_count" in cols
            for sid in clean_ids:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE id = ? LIMIT 1", (sid,)
                ).fetchone()
                if row is None:
                    continue
                cur = row
                if has_parent:
                    seen = {str(cur["id"])}
                    for _ in range(8):
                        child_sql = (
                            "SELECT * FROM sessions WHERE parent_session_id = ? "
                            + ("AND archived = 0 " if has_archived else "")
                            + "ORDER BY started_at DESC LIMIT 1"
                        )
                        child = conn.execute(child_sql, (cur["id"],)).fetchone()
                        if child is None or str(child["id"]) in seen:
                            break
                        seen.add(str(child["id"]))
                        cur = child
                resolved_id = str(cur["id"])
                archived = bool(cur["archived"]) if has_archived else False
                hidden = bool(cur["hidden"]) if has_hidden else False
                source = str(cur["source"] or "").strip().lower()
                if has_msg_count:
                    msg_counts[sid] = int(cur["message_count"] or 0)
                    msg_counts[resolved_id] = int(cur["message_count"] or 0)
                if hidden or source in {"cron", "subagent"}:
                    special_ids.add(sid)
                    special_ids.add(resolved_id)
                    continue
                if not archived:
                    live_map[sid] = resolved_id
    except Exception as exc:
        logger.debug("Auto-Topics state.db inspection skipped: %s", exc)
        return None, set(), {}
    return live_map, special_ids, msg_counts


def read_hermes_session_title(
    hermes_home: Optional[Path], session_id: str
) -> Optional[tuple[str, str]]:
    """Return ``(title, title_source)`` from ``state.db`` for ``session_id``, if present."""
    clean_sid = (session_id or "").strip()
    if not clean_sid or hermes_home is None:
        return None
    db_path = Path(hermes_home) / "state.db"
    if not db_path.exists():
        return None
    try:
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            conn.row_factory = sqlite3.Row
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "title" not in cols:
                return None
            sel = "title, title_source" if "title_source" in cols else "title, '' AS title_source"
            row = conn.execute(
                f"SELECT {sel} FROM sessions WHERE id = ? LIMIT 1", (clean_sid,)
            ).fetchone()
            if row is None:
                return None
            return (str(row["title"] or "").strip(), str(row["title_source"] or "").strip())
    except Exception:
        return None


def write_hermes_session_title(
    hermes_home: Optional[Path],
    session_id: str,
    title: str,
    *,
    force: bool = False,
) -> bool:
    """Write ``title`` onto ``sessions`` in ``state.db`` (respecting manual user renames unless ``force=True``)."""
    clean_sid = (session_id or "").strip()
    clean_title = (title or "").strip()
    if not clean_sid or not clean_title or hermes_home is None:
        return False
    db_path = Path(hermes_home) / "state.db"
    if not db_path.exists():
        return False
    try:
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            conn.row_factory = sqlite3.Row
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "title" not in cols:
                return False
            has_source = "title_source" in cols
            row = conn.execute(
                "SELECT title" + (", title_source" if has_source else "") + " FROM sessions WHERE id = ? LIMIT 1",
                (clean_sid,),
            ).fetchone()
            if row is None:
                return False
            existing_source = str(row["title_source"] or "").strip() if has_source else ""
            if not force and existing_source == "user":
                return False
            new_source = "user" if force else "auto_topics"
            for attempt in range(1, 11):
                candidate = clean_title if attempt == 1 else f"{clean_title} ({attempt})"
                try:
                    if has_source:
                        conn.execute(
                            "UPDATE sessions SET title = ?, title_source = ? WHERE id = ?",
                            (candidate, new_source, clean_sid),
                        )
                    else:
                        conn.execute(
                            "UPDATE sessions SET title = ? WHERE id = ?",
                            (candidate, clean_sid),
                        )
                    return True
                except sqlite3.IntegrityError:
                    continue
            return False
    except Exception as exc:
        logger.debug("Auto-Topics state.db title sync skipped: %s", exc)
        return False


def clean_user_text(message: str) -> str:
    """Strip transient Hermes [System: ...] banners from a user message."""
    text = (message or "").strip()
    while True:
        stripped = _SYSTEM_BANNER_RE.sub("", text, count=1).strip()
        if stripped == text:
            break
        text = stripped
    return text


def is_internal_system_prompt(message: str) -> bool:
    """True for background Hermes skill/memory review prompts that should not be tracked as topics."""
    text = clean_user_text(message)
    if not text:
        return True
    if _INTERNAL_REVIEW_RE.match(text):
        return True
    return False


def _format_header_word(word: str) -> str:
    clean = word.strip(".,?!;:()[]\"'`")
    if not clean:
        return ""
    if clean.lower() in _ACRONYMS:
        return clean.upper()
    if any(ch.isupper() for ch in clean[1:]):
        return clean
    return clean[0].upper() + clean[1:].lower()


def sanitize_title(raw: str, *, max_words: int = 4) -> str:
    """Normalize a topic title into a crisp 2-4 word header."""
    text = re.sub(r"\s+", " ", (raw or "").strip()).strip("\"'`#*-: .?!")
    if not text:
        return "General Chat"
    # Take only the first line if the model emitted extra lines.
    text = text.splitlines()[0].strip()
    words = [w for w in text.split() if w.strip(".,?!;:()[]\"'`")]
    formatted = [_format_header_word(w) for w in words[:max_words]]
    formatted = [w for w in formatted if w]
    if not formatted:
        return "General Chat"
    title = " ".join(formatted)
    if len(title) > 36:
        title = title[:36].rsplit(" ", 1)[0].rstrip(".,;:-") or title[:36]
    return title


def derive_fallback_title(message: str) -> str:
    """Create a crisp 2-4 word Title Case header from the first user message."""
    clean = clean_user_text(message)
    clean = re.sub(r"@image:\S+", "", clean)
    clean = re.sub(r"https?://\S+", "", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    clean = re.sub(
        r"^(hey|hi|hello|hermes|please|can you|could you|help me|i want to|i would like to)\b[\s,:-]*",
        "",
        clean,
        flags=re.IGNORECASE,
    )
    clean = clean.strip(" .?!,;:-")
    if not clean:
        return "General Chat"
    raw_words = [w.strip(".,?!;:()[]\"'`") for w in clean.split()]
    keywords = [w for w in raw_words if w and w.lower() not in _STOPWORDS and len(w) > 1]
    chosen = keywords[:3] if len(keywords) >= 2 else [w for w in raw_words if w][:3]
    return sanitize_title(" ".join(chosen), max_words=4)


def is_short_continuation(message: str, active_topic: Optional[Topic], now: Optional[float] = None) -> bool:
    """True when the message is an obvious short follow-up to a recently active topic."""
    if active_topic is None:
        return False
    now = time.time() if now is None else now
    if (now - active_topic.updated_at) > STICKY_WINDOW_SECONDS:
        return False
    stripped = (message or "").strip()
    if not stripped:
        return True
    words = stripped.split()
    if len(words) <= 5:
        return True
    if len(words) <= 8 and _CONTINUATION_RE.match(stripped):
        return True
    return False


class TopicRouter:
    """Routes each incoming user message to a continuing or new topic."""

    def __init__(
        self,
        store: TopicStore,
        embedder: Optional[LocalEmbedder],
        llm_getter: Optional[Callable[[], Any]] = None,
    ):
        self.store = store
        self.embedder = embedder
        self._llm_getter = llm_getter

    def _get_llm(self) -> Any:
        if self._llm_getter is None:
            return None
        try:
            return self._llm_getter()
        except Exception:
            return None

    def route(
        self,
        user_text: str,
        *,
        now: Optional[float] = None,
        allow_sticky: bool = True,
    ) -> RoutingDecision:
        user_text = clean_user_text(user_text)
        now = time.time() if now is None else now
        mode = self.store.get_mode()
        active_id = self.store.get_active_topic_id()
        active_topic = self.store.get_topic(active_id) if active_id else None

        # Tier 0a: Pinned topic always wins.
        pinned_id = self.store.get_pinned_topic_id()
        if pinned_id:
            pinned = self.store.get_topic(pinned_id)
            if pinned:
                vec = self._maybe_embed(user_text, mode)
                return RoutingDecision(
                    action="pinned",
                    topic_id=pinned.id,
                    topic_title=pinned.title,
                    previous_topic_id=active_id,
                    turn_count=pinned.turn_count,
                    last_active_age=format_age(pinned.updated_at, now),
                    method="pinned",
                    score=1.0,
                    embedding=vec,
                    session_id=pinned.session_id,
                )
            self.store.set_pinned_topic_id(None)

        # Tier 0b: Bootstrap first topic if none exist yet.
        all_topics = self.store.list_topics(limit=200)
        if not all_topics:
            vec = self._maybe_embed(user_text, mode)
            title = self._generate_title_or_fallback(user_text)
            topic = self.store.create_topic(title, summary=user_text[:180], centroid=vec)
            return RoutingDecision(
                action="new",
                topic_id=topic.id,
                topic_title=topic.title,
                previous_topic_id=None,
                turn_count=0,
                last_active_age="just now",
                method="bootstrap",
                score=1.0,
                embedding=vec,
                session_id=topic.session_id,
            )

        # Tier 0c: Short recent continuation sticks to active topic (0 ms, $0).
        if allow_sticky and is_short_continuation(user_text, active_topic, now=now) and active_topic is not None:
            vec = self._maybe_embed(user_text, mode)
            return RoutingDecision(
                action="continue",
                topic_id=active_topic.id,
                topic_title=active_topic.title,
                previous_topic_id=active_topic.id,
                turn_count=active_topic.turn_count,
                last_active_age=format_age(active_topic.updated_at, now),
                method="heuristic",
                score=1.0,
                embedding=vec,
                session_id=active_topic.session_id,
            )

        # Tier 1: Local CPU ONNX embeddings (default in hybrid mode).
        vec = self._maybe_embed(user_text, mode)
        ranked: list[tuple[Topic, float]] = []
        if mode == "hybrid" and vec is not None:
            ranked = self.store.rank_topics_by_embedding(vec, limit=6)
            if ranked:
                top_topic, top_score = ranked[0]
                second_score = ranked[1][1] if len(ranked) > 1 else 0.0
                margin = top_score - second_score

                if top_score >= HIGH_MATCH_THRESHOLD and (len(ranked) == 1 or margin >= MARGIN_THRESHOLD):
                    action = "continue" if (active_topic and top_topic.id == active_topic.id) else "switch"
                    return RoutingDecision(
                        action=action,
                        topic_id=top_topic.id,
                        topic_title=top_topic.title,
                        previous_topic_id=active_id,
                        turn_count=top_topic.turn_count,
                        last_active_age=format_age(top_topic.updated_at, now),
                        method="embedding",
                        score=top_score,
                        embedding=vec,
                    )

                if top_score < NEW_TOPIC_THRESHOLD:
                    title = self._generate_title_or_fallback(user_text)
                    new_topic = self.store.create_topic(title, summary=user_text[:180], centroid=vec)
                    return RoutingDecision(
                        action="new",
                        topic_id=new_topic.id,
                        topic_title=new_topic.title,
                        previous_topic_id=active_id,
                        turn_count=0,
                        last_active_age="just now",
                        method="embedding",
                        score=top_score,
                        embedding=vec,
                    )

        # Tier 2: Fast auxiliary LLM tie-breaker (only on ambiguous embeddings or llm mode).
        candidates = self._build_candidates(active_topic, ranked, all_topics)
        llm_decision = self._route_with_llm(user_text, active_topic, candidates, vec, now)
        if llm_decision is not None:
            return llm_decision

        # Fail-open fallback if LLM is unavailable: match top topic if reasonably close,
        # otherwise start a new topic instead of dumping unrelated prompts into one bucket.
        if ranked and ranked[0][1] >= FALLBACK_MATCH_THRESHOLD:
            top_topic, top_score = ranked[0]
            action = "continue" if (active_topic and top_topic.id == active_topic.id) else "switch"
            return RoutingDecision(
                action=action,
                topic_id=top_topic.id,
                topic_title=top_topic.title,
                previous_topic_id=active_id,
                turn_count=top_topic.turn_count,
                last_active_age=format_age(top_topic.updated_at, now),
                method="embedding",
                score=top_score,
                embedding=vec,
            )

        if ranked and vec is not None:
            title = derive_fallback_title(user_text)
            new_topic = self.store.create_topic(title, summary=user_text[:180], centroid=vec)
            return RoutingDecision(
                action="new",
                topic_id=new_topic.id,
                topic_title=new_topic.title,
                previous_topic_id=active_id,
                turn_count=0,
                last_active_age="just now",
                method="embedding",
                score=ranked[0][1],
                embedding=vec,
            )

        fallback_topic = active_topic or all_topics[0]
        return RoutingDecision(
            action="continue",
            topic_id=fallback_topic.id,
            topic_title=fallback_topic.title,
            previous_topic_id=active_id,
            turn_count=fallback_topic.turn_count,
            last_active_age=format_age(fallback_topic.updated_at, now),
            method="heuristic",
            score=0.0,
            embedding=vec,
            session_id=fallback_topic.session_id,
        )

    def route_for_session(
        self,
        user_text: str,
        *,
        current_session_id: str = "",
        hermes_home: Optional[Path] = None,
        now: Optional[float] = None,
    ) -> RoutingDecision:
        """Route a message with ``1 Topic = 1 Hermes Session`` resolution.

        Validates bound ``session_id``s against ``state.db`` (when available),
        synchronizes the active topic from ``current_session_id`` when viewing a
        topic chat, and returns a ``RoutingDecision`` whose ``session_id`` names
        the target Hermes chat (or ``None`` when Desktop should open a fresh chat).
        """
        clean_sid = (current_session_id or "").strip()
        mode = self.store.get_mode()
        if mode == "off" or is_internal_system_prompt(user_text):
            return RoutingDecision(
                action="passthrough",
                topic_id="",
                topic_title="",
                previous_topic_id=None,
                turn_count=0,
                last_active_age="",
                method="off",
                session_id=clean_sid or None,
            )

        all_topics = self.store.list_topics(limit=200)
        candidate_sids = {t.session_id for t in all_topics if t.session_id}
        if clean_sid:
            candidate_sids.add(clean_sid)

        live_map, special_ids, msg_counts = inspect_hermes_sessions(
            hermes_home, {s for s in candidate_sids if s}
        )
        if clean_sid and clean_sid in special_ids:
            # Never hijack hidden Bot Mode forever-chats, cron sessions, or subagents.
            return RoutingDecision(
                action="passthrough",
                topic_id="",
                topic_title="",
                previous_topic_id=None,
                turn_count=0,
                last_active_age="",
                method="off",
                session_id=clean_sid,
            )

        if live_map is not None:
            for t in all_topics:
                if not t.session_id:
                    continue
                resolved = live_map.get(t.session_id)
                if resolved is None:
                    self.store.clear_topic_session(t.id)
                elif resolved != t.session_id:
                    self.store.bind_topic_session(t.id, resolved)

        bound_current = self.store.get_topic_by_session(clean_sid) if clean_sid else None
        if bound_current is not None:
            self.store.set_active_topic_id(bound_current.id)
            allow_sticky = True
        else:
            # On a blank New Chat draft (clean_sid == ""), don't force sticky short
            # follow-ups onto an old chat unless it matches semantically or is pinned.
            allow_sticky = bool(clean_sid)

        decision = self.route(user_text, now=now, allow_sticky=allow_sticky)
        matched = self.store.get_topic(decision.topic_id)
        if matched is None:
            return decision

        target_sid = matched.session_id
        if target_sid:
            decision.session_id = target_sid
            if decision.action != "pinned":
                decision.action = "continue" if (clean_sid and target_sid == clean_sid) else "switch"
            self.store.set_active_topic_id(matched.id)
            return decision

        # Topic has no bound session yet: claim current_session_id ONLY if it is a
        # clean unowned session (not bound to another topic and not already populated
        # with unrelated chat history).
        can_claim_current = False
        if clean_sid and bound_current is None:
            if not self.store.session_has_other_topics(clean_sid, matched.id):
                existing_msgs = msg_counts.get(clean_sid, 0) if live_map is not None else 0
                if existing_msgs == 0 or matched.turn_count > 0:
                    can_claim_current = existing_msgs == 0

        if can_claim_current:
            self.store.bind_topic_session(matched.id, clean_sid)
            decision.session_id = clean_sid
            if decision.action != "pinned":
                decision.action = "continue"
        else:
            decision.session_id = None
            if decision.action != "pinned":
                decision.action = "new"

        self.store.set_active_topic_id(matched.id)
        return decision

    def _maybe_embed(self, text: str, mode: str) -> Optional[list[float]]:
        if mode != "hybrid" or self.embedder is None:
            return None
        return self.embedder.embed(text)

    @staticmethod
    def _build_candidates(
        active_topic: Optional[Topic],
        ranked: list[tuple[Topic, float]],
        all_topics: list[Topic],
        limit: int = 6,
    ) -> list[Topic]:
        seen: set[str] = set()
        out: list[Topic] = []
        if active_topic is not None:
            seen.add(active_topic.id)
            out.append(active_topic)
        for topic, _score in ranked:
            if topic.id not in seen:
                seen.add(topic.id)
                out.append(topic)
            if len(out) >= limit:
                return out
        for topic in all_topics:
            if topic.id not in seen:
                seen.add(topic.id)
                out.append(topic)
            if len(out) >= limit:
                break
        return out

    def _generate_title_or_fallback(self, user_text: str) -> str:
        clean = clean_user_text(user_text)
        llm = self._get_llm()
        if llm is None:
            return derive_fallback_title(clean)
        try:
            result = llm.complete(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Generate a crisp 2-3 word topic header in Title Case for the user's message "
                            "(max 4 words, no sentences, no quotes, no punctuation). "
                            "Examples: 'Intel Ethernet Fix', 'Omarchy Typo Search', 'Auto-Topics Plugin'. "
                            "Reply with ONLY the header."
                        ),
                    },
                    {"role": "user", "content": clean[:500]},
                ],
                task=AUX_TASK_KEY,
                max_tokens=16,
                temperature=0.0,
                purpose="auto_topics.title",
            )
            title = (getattr(result, "text", "") or "").strip()
            if title:
                return sanitize_title(title, max_words=4)
        except Exception as exc:
            logger.debug("Auto-Topics title generation skipped: %s", exc)
        return derive_fallback_title(clean)

    def _route_with_llm(
        self,
        user_text: str,
        active_topic: Optional[Topic],
        candidates: list[Topic],
        vec: Optional[list[float]],
        now: float,
    ) -> Optional[RoutingDecision]:
        llm = self._get_llm()
        if llm is None:
            return None

        lines = []
        for t in candidates:
            marker = " [ACTIVE]" if (active_topic and t.id == active_topic.id) else ""
            summary = t.summary.replace("\n", " ")[:140]
            lines.append(f"- {t.id}{marker}: {t.title} — {summary}")

        instructions = (
            "Route the user's incoming message to the right conversation topic.\n"
            "Choose:\n"
            "- 'continue' if it continues the [ACTIVE] topic\n"
            "- 'switch' if it clearly belongs to one of the other listed topics\n"
            "- 'new' if it introduces a distinctly new, unrelated topic\n\n"
            "Existing topics:\n" + "\n".join(lines)
        )

        try:
            res = llm.complete_structured(
                instructions=instructions,
                input=[{"type": "text", "text": f"Incoming message:\n{user_text[:1000]}"}],
                json_schema=_ROUTING_SCHEMA,
                schema_name="auto_topic_route",
                task=AUX_TASK_KEY,
                temperature=0.0,
                max_tokens=64,
                purpose="auto_topics.route",
            )
        except Exception as exc:
            logger.warning("Auto-Topics LLM router failed open: %s", exc)
            return None

        parsed = getattr(res, "parsed", None)
        if not isinstance(parsed, dict):
            return None

        action = parsed.get("action")
        target_id = str(parsed.get("topic_id") or "").strip()
        title = str(parsed.get("title") or "").strip()
        active_id = active_topic.id if active_topic else None

        if action == "new":
            new_topic = self.store.create_topic(
                sanitize_title(title, max_words=4) if title else derive_fallback_title(user_text),
                summary=clean_user_text(user_text)[:180],
                centroid=vec,
            )
            return RoutingDecision(
                action="new",
                topic_id=new_topic.id,
                topic_title=new_topic.title,
                previous_topic_id=active_id,
                turn_count=0,
                last_active_age="just now",
                method="llm",
                score=1.0,
                embedding=vec,
            )

        target = self.store.get_topic(target_id) if target_id else None
        if target is None and action == "continue":
            target = active_topic
        if target is None:
            return None

        resolved_action = "continue" if (active_topic and target.id == active_topic.id) else "switch"
        return RoutingDecision(
            action=resolved_action,
            topic_id=target.id,
            topic_title=target.title,
            previous_topic_id=active_id,
            turn_count=target.turn_count,
            last_active_age=format_age(target.updated_at, now),
            method="llm",
            score=1.0,
            embedding=vec,
        )
