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
from hermes_constants import get_hermes_home

router = APIRouter()

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_STORE_LOCK = threading.Lock()
_STORES: dict[Path, Any] = {}


def _load_store_module():
    mod_name = "hermes_auto_topics_store_api"
    mod = sys.modules.get(mod_name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(mod_name, _PLUGIN_ROOT / "store.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load Auto-Topics store from {_PLUGIN_ROOT / 'store.py'}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _get_store():
    store_mod = _load_store_module()
    db_path = Path(get_hermes_home()) / "plugin-data" / "auto-topics" / "topics.db"
    with _STORE_LOCK:
        store = _STORES.get(db_path)
        if store is None:
            store = store_mod.TopicStore(db_path)
            _STORES[db_path] = store
        return store, store_mod


def _serialize_state() -> dict[str, Any]:
    store, store_mod = _get_store()
    active_id = store.get_active_topic_id()
    pinned_id = store.get_pinned_topic_id()
    topics = store.list_topics(limit=100)
    return {
        "mode": store.get_mode(),
        "verbose": store.is_verbose(),
        "active_topic_id": active_id,
        "pinned_topic_id": pinned_id,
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


@router.post("/switch")
def api_switch(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    topic = store.get_topic(topic_id) if topic_id else None
    if topic is None:
        return {"ok": False, "error": f"Topic not found: {topic_id}", **_serialize_state()}
    store.set_active_topic_id(topic.id)
    _notify_updated()
    return {"ok": True, "switched_to": topic.title, **_serialize_state()}


@router.post("/pin")
def api_pin(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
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
    return {"ok": True, "pinned": True, **_serialize_state()}


@router.post("/set_mode")
def api_set_mode(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
    mode = str((payload or {}).get("mode") or "").strip().lower()
    if mode not in {"hybrid", "llm", "off"}:
        return {"ok": False, "error": f"Invalid mode: {mode}", **_serialize_state()}
    store.set_mode(mode)
    _notify_updated()
    return {"ok": True, **_serialize_state()}


@router.post("/set_verbose")
def api_set_verbose(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
    verbose = bool((payload or {}).get("verbose"))
    store.set_verbose(verbose)
    _notify_updated()
    return {"ok": True, **_serialize_state()}


@router.post("/rename")
def api_rename(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    title = str((payload or {}).get("title") or "").strip()
    updated = store.rename_topic(topic_id, title) if (topic_id and title) else None
    if updated is None:
        return {"ok": False, "error": "Rename failed", **_serialize_state()}
    _notify_updated()
    return {"ok": True, **_serialize_state()}


@router.post("/turns")
def api_turns(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, store_mod = _get_store()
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
        "turns": turns,
    }


@router.post("/delete")
def api_delete(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    store, _ = _get_store()
    topic_id = str((payload or {}).get("topic_id") or "").strip()
    ok = store.delete_topic(topic_id) if topic_id else False
    if ok:
        _notify_updated()
    return {"ok": ok, **_serialize_state()}
