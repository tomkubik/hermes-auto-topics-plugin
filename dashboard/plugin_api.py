"""Dashboard / Desktop REST API routes for Auto-Topics (/api/plugins/auto-topics/*).

Provides the same operations as ``rpc.py`` (``plugin.auto-topics.*``) so the
Desktop plugin works both on the canonical gateway (JSON-RPC) and on
``hermes dashboard`` / ``hermes serve`` (REST via ``ctx.rest``).
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body

router = APIRouter()

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_LOAD_LOCK = threading.Lock()
_PKG_NAME = "hermes_auto_topics_rest_pkg"


def _load_plugin_modules():
    """Return ``(engine_mod, router_mod, store_mod)``, reusing the live plugin modules when loaded."""
    engine_file = (_PLUGIN_ROOT / "engine.py").resolve()
    router_file = (_PLUGIN_ROOT / "router.py").resolve()
    store_file = (_PLUGIN_ROOT / "store.py").resolve()

    found_engine = None
    found_router = None
    found_store = None
    for mod in list(sys.modules.values()):
        mf = getattr(mod, "__file__", None)
        if not mf:
            continue
        try:
            resolved = Path(mf).resolve()
        except Exception:
            continue
        if resolved == engine_file and hasattr(mod, "get_shared_engine"):
            found_engine = mod
        elif resolved == router_file and hasattr(mod, "TopicRouter"):
            found_router = mod
        elif resolved == store_file and hasattr(mod, "TopicStore"):
            found_store = mod

    if found_engine and found_router and found_store:
        return found_engine, found_router, found_store

    with _LOAD_LOCK:
        if _PKG_NAME not in sys.modules:
            pkg_spec = importlib.util.spec_from_file_location(
                _PKG_NAME,
                _PLUGIN_ROOT / "__init__.py",
                submodule_search_locations=[str(_PLUGIN_ROOT)],
            )
            if pkg_spec is None or pkg_spec.loader is None:
                raise RuntimeError(f"Cannot load Auto-Topics package from {_PLUGIN_ROOT}")
            pkg_mod = importlib.util.module_from_spec(pkg_spec)
            sys.modules[_PKG_NAME] = pkg_mod
            pkg_spec.loader.exec_module(pkg_mod)
        return (
            sys.modules[f"{_PKG_NAME}.engine"],
            sys.modules[f"{_PKG_NAME}.router"],
            sys.modules[f"{_PKG_NAME}.store"],
        )


def _get_engine():
    engine_mod, router_mod, store_mod = _load_plugin_modules()
    return engine_mod.get_shared_engine(), router_mod, store_mod


def _serialize_state() -> dict[str, Any]:
    engine, _router_mod, store_mod = _get_engine()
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
                "age": store_mod.format_age(t.updated_at),
                "active": t.id == active_id,
                "pinned": t.id == pinned_id,
                "session_id": t.session_id,
            }
            for t in topics
        ],
    }


def _notify_updated() -> None:
    if "tui_gateway.server" not in sys.modules and "hermes_cli.plugin_host_child" not in sys.modules:
        return
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event("auto-topics", "updated", {})
    except Exception:
        pass


@router.get("/list")
@router.post("/list")
def api_list() -> dict[str, Any]:
    return _serialize_state()


@router.post("/route")
def api_route(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    text = str((payload or {}).get("text") or "")
    session_id = str((payload or {}).get("session_id") or "").strip()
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
        **_serialize_state(),
    }


@router.post("/bind_session")
def api_bind_session(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    session_id = str((payload or {}).get("session_id") or "").strip()
    title = str((payload or {}).get("title") or "").strip()
    if not topic_id or not session_id:
        return {"ok": False, "error": "topic_id and session_id required", **_serialize_state()}
    updated = store.bind_topic_session(topic_id, session_id)
    if updated is None:
        return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state()}
    effective_title = title or updated.title
    if title and title != updated.title:
        updated = store.rename_topic(topic_id, title) or updated
    router_mod.write_hermes_session_title(engine.get_hermes_home(), session_id, effective_title)
    _notify_updated()
    return {
        "ok": True,
        "topic_id": updated.id,
        "session_id": updated.session_id,
        "title": updated.title,
        **_serialize_state(),
    }


@router.post("/switch")
def api_switch(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    topic = store.get_topic(topic_id) if topic_id else None
    if topic is None:
        return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state()}
    store.set_active_topic_id(topic.id)
    _notify_updated()
    return {
        "ok": True,
        "switched_to": topic.title,
        "session_id": topic.session_id,
        **_serialize_state(),
    }


@router.post("/pin")
def api_pin(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    if not topic_id or store.get_pinned_topic_id() == topic_id:
        store.set_pinned_topic_id(None)
        _notify_updated()
        return {"ok": True, "pinned": False, **_serialize_state()}
    topic = store.get_topic(topic_id)
    if topic is None:
        return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state()}
    store.set_pinned_topic_id(topic.id)
    store.set_active_topic_id(topic.id)
    _notify_updated()
    return {"ok": True, "pinned": True, "session_id": topic.session_id, **_serialize_state()}


@router.post("/set_mode")
def api_set_mode(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    mode = str((payload or {}).get("mode") or "").strip().lower()
    if mode not in {"hybrid", "llm", "off"}:
        return {"ok": False, "error": f"Invalid mode: {mode}", **_serialize_state()}
    store.set_mode(mode)
    _notify_updated()
    return {"ok": True, **_serialize_state()}


@router.post("/set_verbose")
def api_set_verbose(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    verbose = bool((payload or {}).get("verbose"))
    store.set_verbose(verbose)
    _notify_updated()
    return {"ok": True, **_serialize_state()}


@router.post("/rename")
def api_rename(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    title = str((payload or {}).get("title") or "").strip()
    updated = store.rename_topic(topic_id, title) if (topic_id and title) else None
    if updated is None:
        return {"ok": False, "error": "Rename failed", **_serialize_state()}
    if updated.session_id:
        router_mod.write_hermes_session_title(
            engine.get_hermes_home(), updated.session_id, updated.title, force=True
        )
    _notify_updated()
    return {"ok": True, "session_id": updated.session_id, **_serialize_state()}


@router.post("/turns")
def api_turns(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    limit = max(1, min(200, int((payload or {}).get("limit") or 100)))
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
                "age": store_mod.format_age(r.created_at),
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


@router.post("/delete")
def api_delete(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    engine, _router_mod, _store_mod = _get_engine()
    store = engine.get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    ok = store.delete_topic(topic_id) if topic_id else False
    if ok:
        _notify_updated()
    return {"ok": ok, **_serialize_state()}
