"""Gateway JSON-RPC methods for the Auto-Topics Desktop UI plugin."""

from __future__ import annotations

from typing import Any, Callable

from .engine import AutoTopicsEngine
from .router import write_hermes_session_title
from .store import format_age


def _serialize_state(engine: AutoTopicsEngine) -> dict[str, Any]:
    store = engine.get_store()
    active_id = store.get_active_topic_id()
    pinned_id = store.get_pinned_topic_id()
    topics = store.list_topics(limit=100)
    return {
        "mode": store.get_mode(),
        "verbose": store.is_verbose(),
        "active_topic_id": active_id,
        "pinned_topic_id": pinned_id,
        "embedder": engine.get_embedder().status_text,
        "topics": [
            {
                "id": t.id,
                "title": t.title,
                "summary": t.summary,
                "turn_count": t.turn_count,
                "updated_at": t.updated_at,
                "age": format_age(t.updated_at),
                "active": t.id == active_id,
                "pinned": t.id == pinned_id,
                "session_id": t.session_id,
            }
            for t in topics
        ],
    }


def _notify_updated() -> None:
    try:
        import sys
        if "tui_gateway.server" in sys.modules or "hermes_cli.plugin_host_child" in sys.modules:
            from hermes_cli.plugin_events import broadcast_plugin_event
            broadcast_plugin_event("auto-topics", "updated", {})
    except Exception:
        pass


def register_rpc_methods(ctx, engine_getter: Callable[[], AutoTopicsEngine]) -> None:
    """Expose plugin.auto-topics.* RPC methods for desktop/plugin.js."""

    def rpc_list(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return _serialize_state(engine_getter())

    def rpc_switch(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        topic = store.get_topic(topic_id) if topic_id else None
        if topic is None:
            return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state(engine)}
        store.set_active_topic_id(topic.id)
        _notify_updated()
        return {
            "ok": True,
            "switched_to": topic.title,
            "session_id": topic.session_id,
            **_serialize_state(engine),
        }

    def rpc_pin(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        if not topic_id or store.get_pinned_topic_id() == topic_id:
            store.set_pinned_topic_id(None)
            _notify_updated()
            return {"ok": True, "pinned": False, **_serialize_state(engine)}
        topic = store.get_topic(topic_id)
        if topic is None:
            return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state(engine)}
        store.set_pinned_topic_id(topic.id)
        store.set_active_topic_id(topic.id)
        _notify_updated()
        return {"ok": True, "pinned": True, "session_id": topic.session_id, **_serialize_state(engine)}

    def rpc_set_mode(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        mode = str((params or {}).get("mode") or "").strip().lower()
        if mode not in {"hybrid", "llm", "off"}:
            return {"ok": False, "error": f"Invalid mode: {mode}", **_serialize_state(engine)}
        store.set_mode(mode)
        _notify_updated()
        return {"ok": True, **_serialize_state(engine)}

    def rpc_set_verbose(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        verbose = bool((params or {}).get("verbose"))
        store.set_verbose(verbose)
        _notify_updated()
        return {"ok": True, **_serialize_state(engine)}

    def rpc_rename(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        title = str((params or {}).get("title") or "").strip()
        updated = store.rename_topic(topic_id, title) if (topic_id and title) else None
        if updated is None:
            return {"ok": False, "error": "Rename failed", **_serialize_state(engine)}
        if updated.session_id:
            write_hermes_session_title(
                engine.get_hermes_home(), updated.session_id, updated.title, force=True
            )
        _notify_updated()
        return {"ok": True, "session_id": updated.session_id, **_serialize_state(engine)}

    def rpc_turns(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        limit = max(1, min(200, int((params or {}).get("limit") or 100)))
        topic = store.get_topic(topic_id) if topic_id else None
        if topic is None:
            return {"ok": False, "error": f"Topic not found: {topic_id}", "turns": []}
        rows = store.list_topic_turns(topic.id, limit=limit) if hasattr(store, "list_topic_turns") else []
        if rows:
            turns = [
                {
                    "id": r.id,
                    "user": r.user_text[:4000],
                    "assistant": r.assistant_text[:6000],
                    "created_at": r.created_at,
                    "age": format_age(r.created_at),
                }
                for r in rows
            ]
        else:
            msgs = store.get_topic_messages(topic.id, max_turns=limit)
            turns = []
            i = 0
            while i < len(msgs):
                role = msgs[i].get("role")
                if role == "user":
                    user_text = str(msgs[i].get("content") or "")
                    assistant_text = ""
                    if i + 1 < len(msgs) and msgs[i + 1].get("role") == "assistant":
                        assistant_text = str(msgs[i + 1].get("content") or "")
                        i += 1
                    turns.append({"user": user_text[:4000], "assistant": assistant_text[:6000], "age": ""})
                i += 1
        return {
            "ok": True,
            "topic_id": topic.id,
            "title": topic.title,
            "turn_count": topic.turn_count,
            "session_id": topic.session_id,
            "turns": turns,
        }

    def rpc_delete(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        ok = store.delete_topic(topic_id) if topic_id else False
        if ok:
            _notify_updated()
        return {"ok": ok, **_serialize_state(engine)}

    def rpc_route(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        text = str((params or {}).get("text") or "")
        session_id = str((params or {}).get("session_id") or "").strip()
        decision = engine.route_pre_submit(text, session_id=session_id)
        _notify_updated()
        return {
            "ok": True,
            "action": decision.action,
            "topic_id": decision.topic_id,
            "topic_title": decision.topic_title,
            "session_id": decision.session_id,
            "method": decision.method,
            "score": decision.score,
            **_serialize_state(engine),
        }

    def rpc_bind_session(params: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        engine = engine_getter()
        store = engine.get_store()
        topic_id = str((params or {}).get("topic_id") or "").strip()
        session_id = str((params or {}).get("session_id") or "").strip()
        title = str((params or {}).get("title") or "").strip()
        if not topic_id or not session_id:
            return {"ok": False, "error": "topic_id and session_id required", **_serialize_state(engine)}
        updated = store.bind_topic_session(topic_id, session_id)
        if updated is None:
            return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state(engine)}
        effective_title = title or updated.title
        if title and title != updated.title:
            updated = store.rename_topic(topic_id, title) or updated
        write_hermes_session_title(engine.get_hermes_home(), session_id, effective_title)
        _notify_updated()
        return {
            "ok": True,
            "topic_id": updated.id,
            "session_id": updated.session_id,
            "title": updated.title,
            **_serialize_state(engine),
        }

    ctx.register_rpc("list", rpc_list)
    ctx.register_rpc("switch", rpc_switch)
    ctx.register_rpc("pin", rpc_pin)
    ctx.register_rpc("set_mode", rpc_set_mode)
    ctx.register_rpc("set_verbose", rpc_set_verbose)
    ctx.register_rpc("rename", rpc_rename)
    ctx.register_rpc("turns", rpc_turns)
    ctx.register_rpc("delete", rpc_delete)
    ctx.register_rpc("route", rpc_route)
    ctx.register_rpc("bind_session", rpc_bind_session)
