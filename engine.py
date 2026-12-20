"""AutoTopicsEngine: ContextEngine implementation for sessionless topic routing."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from agent.context_engine import ContextEngine
from hermes_constants import get_hermes_home

from .embeddings import LocalEmbedder
from .router import (
    AUX_TASK_KEY,
    RoutingDecision,
    TopicRouter,
    clean_user_text,
    is_internal_system_prompt,
    read_hermes_session_title,
    write_hermes_session_title,
)
from .store import TopicStore

logger = logging.getLogger("hermes.plugins.auto_topics")


def extract_text(content: Any) -> str:
    """Flatten OpenAI message content (str or content-part list) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return ""


class PreRouteCache:
    """Short-lived handoff from pre-submit Desktop `/route` -> `select_context` so we never double-route."""

    def __init__(self, ttl_seconds: float = 45.0) -> None:
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[float, RoutingDecision]] = {}

    def put(self, user_text: str, decision: RoutingDecision) -> None:
        key = clean_user_text(user_text)
        if not key:
            return
        now = time.time()
        with self._lock:
            expired = [k for k, (ts, _) in self._entries.items() if (now - ts) > self._ttl]
            for k in expired:
                self._entries.pop(k, None)
            self._entries[key] = (now, decision)

    def pop(self, user_text: str) -> Optional[RoutingDecision]:
        key = clean_user_text(user_text)
        if not key:
            return None
        now = time.time()
        with self._lock:
            entry = self._entries.pop(key, None)
        if entry is None:
            return None
        ts, decision = entry
        if (now - ts) > self._ttl:
            return None
        return decision


class RoutingBadgeRegistry:
    """Thread-safe handoff of the latest routing decision from select_context -> transform_llm_output."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, RoutingDecision] = {}

    def set(self, session_id: str, decision: RoutingDecision) -> None:
        with self._lock:
            self._pending[session_id or "__default__"] = decision

    def pop(self, session_id: str) -> Optional[RoutingDecision]:
        with self._lock:
            return self._pending.pop(session_id or "__default__", None)


def format_routing_badge(decision: RoutingDecision, *, verbose: bool = False) -> Optional[str]:
    """Render a compact markdown footer showing where the turn was routed."""
    if decision.action == "new":
        return f"\n\n---\n*✦ New topic: **{decision.topic_title}***"
    if decision.action == "switch":
        turns_label = "1 turn" if decision.turn_count == 1 else f"{decision.turn_count} turns"
        return (
            f"\n\n---\n*↪ Topic: **{decision.topic_title}** "
            f"(resumed · {turns_label} · last active {decision.last_active_age})*"
        )
    if verbose:
        pin = " (pinned)" if decision.action == "pinned" else ""
        return f"\n\n---\n*↪ Topic: **{decision.topic_title}**{pin}*"
    return None


class AutoTopicsEngine(ContextEngine):
    """ContextEngine that routes every turn into the matching ongoing topic."""

    def __init__(
        self,
        *,
        db_path: Optional[Path] = None,
        embedder: Optional[LocalEmbedder] = None,
        llm_getter: Optional[Callable[[], Any]] = None,
        badge_registry: Optional[RoutingBadgeRegistry] = None,
        preroute_cache: Optional[PreRouteCache] = None,
        context_length: int = 128_000,
        threshold_percent: float = 0.75,
        max_topic_turns: int = 24,
    ):
        self._explicit_db_path = Path(db_path) if db_path else None
        self._embedder = embedder
        self._llm_getter = llm_getter
        self.badge_registry = badge_registry or RoutingBadgeRegistry()
        self.preroute_cache = preroute_cache or PreRouteCache()
        self.max_topic_turns = max_topic_turns

        self.context_length = context_length
        self.threshold_percent = threshold_percent
        self.threshold_tokens = int(context_length * threshold_percent)
        self.threshold_tokens_cap: Optional[int] = None
        self.model_thresholds: dict[str, Any] = {}
        self._threshold_tokens: Optional[int] = None
        self._tail_token_budget: Optional[int] = None
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.compression_count = 0
        self.protect_first_n = 3
        self.protect_last_n = 6

        self._session_id: str = ""
        self._hermes_home: Optional[Path] = None
        self._stores: dict[Path, TopicStore] = {}
        self._store_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight_key: Optional[tuple[str, str]] = None
        self._inflight_decision: Optional[RoutingDecision] = None

    @property
    def name(self) -> str:
        return "auto-topics"

    @staticmethod
    def _coerce_threshold_tokens_cap(value: Any) -> Optional[int]:
        if value is None or isinstance(value, bool):
            return None
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            return None
        return ivalue if ivalue > 0 else None

    @staticmethod
    def _effective_threshold_percent(context_length: int, threshold_percent: float) -> float:
        if context_length and context_length < 512_000:
            return max(threshold_percent, 0.75)
        return threshold_percent

    def _data_dir(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path.parent
        home = self._hermes_home or get_hermes_home()
        return Path(home) / "plugin-data" / "auto-topics"

    def get_store(self) -> TopicStore:
        db_path = self._explicit_db_path or (self._data_dir() / "topics.db")
        with self._store_lock:
            store = self._stores.get(db_path)
            if store is None:
                store = TopicStore(db_path)
                self._stores[db_path] = store
            return store

    def get_embedder(self) -> LocalEmbedder:
        if self._embedder is None:
            self._embedder = LocalEmbedder(self._data_dir() / "models")
        return self._embedder

    def get_router(self) -> TopicRouter:
        return TopicRouter(self.get_store(), self.get_embedder(), self._llm_getter)

    def get_hermes_home(self) -> Optional[Path]:
        if self._explicit_db_path is not None:
            return self._hermes_home
        return Path(self._hermes_home or get_hermes_home())

    def clone_for_agent(self) -> "AutoTopicsEngine":
        clone = AutoTopicsEngine(
            db_path=self._explicit_db_path,
            embedder=self._embedder,
            llm_getter=self._llm_getter,
            badge_registry=self.badge_registry,
            preroute_cache=self.preroute_cache,
            context_length=self.context_length,
            threshold_percent=self.threshold_percent,
            max_topic_turns=self.max_topic_turns,
        )
        clone.threshold_tokens = self.threshold_tokens
        clone.threshold_tokens_cap = self.threshold_tokens_cap
        clone.model_thresholds = dict(self.model_thresholds)
        if hasattr(self, "_config_threshold_percent"):
            clone._config_threshold_percent = self._config_threshold_percent
        clone.protect_first_n = self.protect_first_n
        clone.protect_last_n = self.protect_last_n
        return clone

    def route_pre_submit(self, user_text: str, *, session_id: str = "") -> RoutingDecision:
        """Pre-submit routing used by Desktop middleware to jump/create the target topic chat."""
        decision = self.get_router().route_for_session(
            user_text,
            current_session_id=session_id,
            hermes_home=self.get_hermes_home(),
        )
        if decision.topic_id and decision.action != "passthrough":
            self.preroute_cache.put(user_text, decision)
        return decision

    # -- Lifecycle -----------------------------------------------------------

    def on_session_start(self, session_id: str, **kwargs: Any) -> None:
        self._session_id = session_id or ""
        hermes_home = kwargs.get("hermes_home")
        if hermes_home:
            self._hermes_home = Path(hermes_home)
        with self._inflight_lock:
            self._inflight_key = None
            self._inflight_decision = None

    def on_session_reset(self) -> None:
        self.last_prompt_tokens = 0
        self.last_completion_tokens = 0
        self.last_total_tokens = 0
        self.compression_count = 0
        with self._inflight_lock:
            self._inflight_key = None
            self._inflight_decision = None

    def update_from_response(self, usage: dict[str, Any]) -> None:
        if not isinstance(usage, dict):
            return
        self.last_prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        self.last_completion_tokens = int(
            usage.get("completion_tokens") or usage.get("output_tokens") or 0
        )
        self.last_total_tokens = int(
            usage.get("total_tokens") or (self.last_prompt_tokens + self.last_completion_tokens)
        )

    def should_compress(self, prompt_tokens: int | None = None) -> bool:
        tokens = self.last_prompt_tokens if prompt_tokens is None else prompt_tokens
        return self.threshold_tokens > 0 and tokens >= self.threshold_tokens

    def get_status(self) -> dict[str, Any]:
        store = self.get_store()
        active_id = store.get_active_topic_id()
        active = store.get_topic(active_id) if active_id else None
        last_prompt = max(self.last_prompt_tokens, 0)
        usage_percent = min(100, last_prompt / self.context_length * 100) if self.context_length else 0
        return {
            "engine": self.name,
            "mode": store.get_mode(),
            "active_topic": active.title if active else None,
            "topic_count": len(store.list_topics(limit=500)),
            "embedder": self.get_embedder().status_text,
            "last_prompt_tokens": last_prompt,
            "threshold_tokens": self.threshold_tokens,
            "context_length": self.context_length,
            "usage_percent": usage_percent,
            "compression_count": self.compression_count,
        }

    # -- Per-turn context selection & observation ----------------------------

    def select_context(
        self,
        request_messages: list[dict[str, Any]],
        *,
        conversation_messages: list[dict[str, Any]] | None = None,
        incoming_message: dict[str, Any] | None = None,
        budget_tokens: int = 0,
    ) -> Any:  # type: ignore[override]
        if not request_messages:
            return None

        store = self.get_store()
        if store.get_mode() == "off":
            return None

        # Split leading system prompt(s) from the rest.
        system_msgs: list[dict[str, Any]] = []
        idx = 0
        while idx < len(request_messages) and request_messages[idx].get("role") == "system":
            system_msgs.append(request_messages[idx])
            idx += 1
        non_system = request_messages[idx:]
        if not non_system:
            return None

        # Locate the last real user message (start of the current turn's in-flight messages).
        last_user_idx = None
        for i in range(len(non_system) - 1, -1, -1):
            if non_system[i].get("role") == "user":
                last_user_idx = i
                break
        if last_user_idx is None:
            return None

        in_flight = non_system[last_user_idx:]
        raw_user_text = extract_text(
            incoming_message.get("content")
            if isinstance(incoming_message, dict) and incoming_message.get("content") is not None
            else in_flight[0].get("content")
        ).strip()
        if not raw_user_text or is_internal_system_prompt(raw_user_text):
            return None
        user_text = clean_user_text(raw_user_text)
        if not user_text:
            return None

        # Reuse the routing decision across tool-calling iterations within the same turn,
        # or consume a fresh Desktop pre-submit decision without re-running the router.
        turn_key = (self._session_id, user_text)
        with self._inflight_lock:
            if self._inflight_key == turn_key and self._inflight_decision is not None:
                decision = self._inflight_decision
                is_first_iter = False
            else:
                cached = self.preroute_cache.pop(user_text)
                if cached is not None:
                    decision = cached
                else:
                    decision = self.get_router().route_for_session(
                        user_text,
                        current_session_id=self._session_id,
                        hermes_home=self.get_hermes_home(),
                    )
                if decision.action == "passthrough" or not decision.topic_id:
                    return None
                self._inflight_key = turn_key
                self._inflight_decision = decision
                is_first_iter = True

        topic = store.get_topic(decision.topic_id)
        if is_first_iter:
            # If Desktop created a brand-new session for this topic, bind it 1:1 immediately.
            if (
                self._session_id
                and topic is not None
                and not topic.session_id
                and store.get_topic_by_session(self._session_id) is None
                and not store.session_has_other_topics(self._session_id, topic.id)
            ):
                topic = store.bind_topic_session(topic.id, self._session_id) or topic
                decision.session_id = self._session_id
                write_hermes_session_title(
                    self.get_hermes_home(), self._session_id, topic.title
                )
            store.set_active_topic_id(decision.topic_id)
            self.badge_registry.set(self._session_id, decision)

        # Native 1 Topic = 1 Session pass-through: when this Hermes session exclusively owns
        # this topic (and the topic has no turns stranded in an earlier session), keep Hermes's
        # native request_messages intact so tool calls, reasoning, and attachments stay untouched.
        if (
            self._session_id
            and topic is not None
            and topic.session_id == self._session_id
            and not store.session_has_other_topics(self._session_id, topic.id)
        ):
            return [*system_msgs, *non_system]

        topic_history = store.get_topic_messages(decision.topic_id, max_turns=self.max_topic_turns)
        # Keep strict role alternation: history before the new user message must not end with 'user'.
        while topic_history and topic_history[-1].get("role") == "user":
            topic_history.pop()

        return [*system_msgs, *topic_history, *in_flight]

    def on_turn_complete(
        self,
        messages: list[dict[str, Any]],
        usage: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if usage:
            self.update_from_response(usage)

        with self._inflight_lock:
            decision = self._inflight_decision
            self._inflight_key = None
            self._inflight_decision = None

        if decision is None or not messages:
            return

        store = self.get_store()
        if store.get_mode() == "off":
            return

        # Extract the last user prompt and final assistant text from this completed turn.
        last_user_idx = None
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "user":
                last_user_idx = i
                break
        if last_user_idx is None:
            return

        raw_user_text = extract_text(messages[last_user_idx].get("content")).strip()
        if not raw_user_text or is_internal_system_prompt(raw_user_text):
            return
        user_text = clean_user_text(raw_user_text)
        assistant_text = ""
        for msg in reversed(messages[last_user_idx + 1 :]):
            if msg.get("role") == "assistant":
                txt = extract_text(msg.get("content")).strip()
                if txt:
                    assistant_text = txt
                    break

        if not user_text or not assistant_text:
            return

        # Strip our own routing footer before persisting into topic history.
        clean_assistant = _strip_routing_footer(assistant_text)
        stored_pair = [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": clean_assistant},
        ]

        try:
            store.append_turn(
                decision.topic_id,
                session_id=self._session_id,
                user_text=user_text,
                assistant_text=clean_assistant,
                messages=stored_pair,
                embedding=decision.embedding,
            )
            topic = store.get_topic(decision.topic_id)
            if (
                self._session_id
                and topic is not None
                and not topic.session_id
                and store.get_topic_by_session(self._session_id) is None
                and not store.session_has_other_topics(self._session_id, topic.id)
            ):
                topic = store.bind_topic_session(topic.id, self._session_id) or topic
            if self._session_id and topic is not None and topic.session_id == self._session_id:
                home = self.get_hermes_home()
                title_info = read_hermes_session_title(home, self._session_id)
                if title_info is not None:
                    db_title, db_source = title_info
                    if db_source == "user" and db_title and db_title != topic.title:
                        store.rename_topic(topic.id, db_title)
                    elif db_source != "user":
                        write_hermes_session_title(home, self._session_id, topic.title)
            store.set_active_topic_id(decision.topic_id)
        except Exception as exc:
            logger.warning("Auto-Topics failed to persist turn: %s", exc)

    # -- Compression ---------------------------------------------------------

    def compress(
        self,
        messages: list[dict[str, Any]],
        current_tokens: Optional[int] = None,
        focus_topic: Optional[str] = None,
        force: bool = False,
        memory_context: str = "",
    ) -> list[dict[str, Any]]:
        """Compact a long message list while preserving system prompt and recent tail."""
        if not messages:
            return messages

        system_msgs: list[dict[str, Any]] = []
        idx = 0
        while idx < len(messages) and messages[idx].get("role") == "system":
            system_msgs.append(messages[idx])
            idx += 1
        body = messages[idx:]

        keep_tail = max(2, self.protect_last_n)
        if len(body) <= keep_tail + 2:
            return messages

        middle = body[:-keep_tail]
        tail = body[-keep_tail:]
        # Ensure tail starts on a user message so role alternation stays valid.
        while tail and tail[0].get("role") != "user":
            middle.append(tail.pop(0))
        if not middle or not tail:
            return messages

        summary_text = self._summarize_messages(middle, focus_topic=focus_topic)
        summary_pair = [
            {
                "role": "user",
                "content": f"[Auto-Topics compressed earlier context]\n{summary_text}",
            },
            {
                "role": "assistant",
                "content": "Understood — I have the earlier context summary and will continue from here.",
            },
        ]
        self.compression_count += 1
        return [*system_msgs, *summary_pair, *tail]

    def _summarize_messages(
        self, messages: list[dict[str, Any]], *, focus_topic: Optional[str] = None
    ) -> str:
        snippets = []
        for m in messages:
            role = m.get("role", "unknown")
            txt = extract_text(m.get("content")).strip()
            if txt:
                snippets.append(f"{role}: {txt[:400]}")
        transcript = "\n".join(snippets)[-6000:]

        llm = self._llm_getter() if self._llm_getter else None
        if llm is not None and transcript:
            focus_note = f" Focus especially on: {focus_topic}." if focus_topic else ""
            try:
                res = llm.complete(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Summarize this conversation segment into concise bullet points "
                                "preserving key decisions, facts, code paths, and open questions."
                                + focus_note
                            ),
                        },
                        {"role": "user", "content": transcript},
                    ],
                    task=AUX_TASK_KEY,
                    max_tokens=400,
                    temperature=0.0,
                    purpose="auto_topics.compress",
                )
                text = (getattr(res, "text", "") or "").strip()
                if text:
                    return text
            except Exception as exc:
                logger.debug("Auto-Topics compress LLM fallback: %s", exc)

        # Deterministic fallback when no LLM is available.
        return "\n".join(snippets[-8:])[:2000]


_SHARED_ENGINE_LOCK = threading.Lock()
_SHARED_ENGINE: Optional[AutoTopicsEngine] = None


def set_shared_engine(engine: AutoTopicsEngine) -> None:
    global _SHARED_ENGINE
    with _SHARED_ENGINE_LOCK:
        _SHARED_ENGINE = engine


def get_shared_engine() -> AutoTopicsEngine:
    global _SHARED_ENGINE
    with _SHARED_ENGINE_LOCK:
        if _SHARED_ENGINE is None:
            def _fallback_llm():
                try:
                    from agent.plugin_llm import PluginLlm
                    return PluginLlm(plugin_id="auto-topics")
                except Exception:
                    return None

            _SHARED_ENGINE = AutoTopicsEngine(llm_getter=_fallback_llm)
        return _SHARED_ENGINE


def _strip_routing_footer(text: str) -> str:
    marker = "\n\n---\n*"
    idx = text.rfind(marker)
    if idx != -1:
        tail = text[idx:]
        if "New topic:" in tail or "Topic:" in tail:
            return text[:idx].rstrip()
    return text
