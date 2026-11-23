"""3-tier topic router: local heuristics -> CPU ONNX embeddings -> ctx.llm tie-breaker."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .embeddings import LocalEmbedder
from .store import Topic, TopicStore, format_age

logger = logging.getLogger("hermes.plugins.auto_topics")

AUX_TASK_KEY = "auto_topics_router"

STICKY_WINDOW_SECONDS = 300.0  # 5 minutes
HIGH_MATCH_THRESHOLD = 0.72
NEW_TOPIC_THRESHOLD = 0.36
MARGIN_THRESHOLD = 0.06
FALLBACK_MATCH_THRESHOLD = 0.50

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
            "description": "Short 2-5 word title when action is new; empty string otherwise.",
        },
    },
    "required": ["action", "topic_id", "title"],
    "additionalProperties": False,
}


@dataclass
class RoutingDecision:
    action: str  # "continue" | "switch" | "new" | "pinned"
    topic_id: str
    topic_title: str
    previous_topic_id: Optional[str]
    turn_count: int
    last_active_age: str
    method: str  # "pinned" | "heuristic" | "embedding" | "llm" | "bootstrap"
    score: float = 0.0
    embedding: Optional[list[float]] = None


def derive_fallback_title(message: str) -> str:
    """Create a clean 2-6 word fallback title from the first message."""
    clean = re.sub(r"\s+", " ", (message or "").strip())
    clean = re.sub(r"^(hey|hi|hello|hermes|please|can you|could you|help me)\b[\s,:-]*", "", clean, flags=re.IGNORECASE)
    clean = clean.strip(" .?!,;:-")
    if not clean:
        return "General Chat"
    words = clean.split()[:6]
    title = " ".join(words)
    if len(title) > 48:
        title = title[:45].rstrip() + "..."
    return title[0].upper() + title[1:]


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

    def route(self, user_text: str, *, now: Optional[float] = None) -> RoutingDecision:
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
            )

        # Tier 0c: Short recent continuation sticks to active topic (0 ms, $0).
        if is_short_continuation(user_text, active_topic, now=now) and active_topic is not None:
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

        # Fail-open fallback if LLM is unavailable: use top embedding match or stay on active topic.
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
        )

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
        llm = self._get_llm()
        if llm is None:
            return derive_fallback_title(user_text)
        try:
            result = llm.complete(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Generate a concise 2-5 word topic title for the user's message. "
                            "Reply with ONLY the title, no quotes or punctuation."
                        ),
                    },
                    {"role": "user", "content": user_text[:500]},
                ],
                task=AUX_TASK_KEY,
                max_tokens=20,
                temperature=0.0,
                purpose="auto_topics.title",
            )
            title = (getattr(result, "text", "") or "").strip().strip("\"'`")
            if title and len(title) <= 64:
                return title
        except Exception as exc:
            logger.debug("Auto-Topics title generation skipped: %s", exc)
        return derive_fallback_title(user_text)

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
                title or derive_fallback_title(user_text),
                summary=user_text[:180],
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
