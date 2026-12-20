"""Slash commands for browsing, switching, correcting, and managing Auto-Topics."""

from __future__ import annotations

import shlex
from typing import Callable

from .engine import AutoTopicsEngine
from .store import format_age


def register_commands(ctx, engine_getter: Callable[[], AutoTopicsEngine]) -> None:
    """Register all conflict-free Auto-Topics slash commands on PluginContext."""

    def handle_topics(raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        parts = _split_args(raw_args)

        if not parts:
            return _render_topic_list(engine)

        sub = parts[0].lower()
        rest = parts[1:]

        if sub in {"switch", "go", "open", "use"}:
            ref = " ".join(rest).strip()
            if not ref:
                return "Usage: /topics switch <number|name>"
            topic = store.resolve_topic_ref(ref)
            if topic is None:
                return f"No topic matching '{ref}'. Run /topics to see available topics."
            store.set_active_topic_id(topic.id)
            return f"Switched active topic to: **{topic.title}** ({topic.turn_count} turns). Your next message will continue it."

        if sub == "mode":
            if not rest:
                return (
                    f"Auto-Topics mode is currently **{store.get_mode()}** "
                    f"(embedder: {engine.get_embedder().status_text}).\n"
                    "Usage: `/topics mode <hybrid|llm|off>`"
                )
            mode = rest[0].lower()
            if mode not in {"hybrid", "llm", "off"}:
                return "Invalid mode. Choose one of: `hybrid`, `llm`, `off`."
            store.set_mode(mode)
            return f"Auto-Topics mode set to **{mode}**."

        if sub == "verbose":
            if not rest:
                state = "on" if store.is_verbose() else "off"
                return f"Verbose topic badge is **{state}**. Usage: `/topics verbose <on|off>`"
            val = rest[0].lower() in {"on", "true", "1", "yes"}
            store.set_verbose(val)
            return f"Verbose topic badge turned **{'on' if val else 'off'}**."

        if sub == "status":
            st = engine.get_status()
            pinned_id = store.get_pinned_topic_id()
            pinned = store.get_topic(pinned_id) if pinned_id else None
            return (
                f"**Auto-Topics Status**\n"
                f"- Mode: `{st['mode']}`\n"
                f"- Embedder: `{st['embedder']}`\n"
                f"- Active topic: {st['active_topic'] or '(none)'}\n"
                f"- Pinned: {pinned.title if pinned else 'no'}\n"
                f"- Total topics: {st['topic_count']}\n"
                f"- Verbose badge: {'on' if store.is_verbose() else 'off'}"
            )

        if sub == "delete":
            ref = " ".join(rest).strip()
            if not ref:
                return "Usage: /topics delete <number|name>"
            topic = store.resolve_topic_ref(ref)
            if topic is None:
                return f"No topic matching '{ref}'."
            store.delete_topic(topic.id)
            return f"Deleted topic **{topic.title}**."

        # Convenience: `/topics 2` or `/topics robotics` jumps straight to that topic.
        topic = store.resolve_topic_ref(raw_args.strip())
        if topic is not None:
            store.set_active_topic_id(topic.id)
            return f"Switched active topic to: **{topic.title}** ({topic.turn_count} turns)."

        return (
            "Usage:\n"
            "- `/topics` — list topics\n"
            "- `/topics <number|name>` — switch active topic\n"
            "- `/topics mode <hybrid|llm|off>` — change routing mode\n"
            "- `/topics verbose <on|off>` — toggle badge on continuing turns\n"
            "- `/topics status` — show router & embedder status\n"
            "- `/topics delete <number|name>` — delete a topic"
        )

    def handle_move(raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        arg = (raw_args or "").strip()
        if not arg:
            return "Usage: `/move <topic number|name>` or `/move new [title]`"

        last_turn = store.get_last_turn()
        if last_turn is None:
            return "No routed turns recorded yet to move."

        parts = _split_args(arg)
        if parts and parts[0].lower() == "new":
            title = " ".join(parts[1:]).strip() or (last_turn.user_text[:48] or "New Topic")
            target = store.create_topic(
                title,
                summary=last_turn.user_text[:180],
                centroid=last_turn.embedding,
            )
        else:
            target = store.resolve_topic_ref(arg)
            if target is None:
                return f"No topic matching '{arg}'. Use `/move new {arg}` to create it."

        moved = store.move_turn(last_turn.id, target.id)
        if moved is None:
            return "Failed to move the last turn."
        src_id, _dst_id = moved
        src = store.get_topic(src_id)
        src_label = src.title if src else src_id
        return f"Moved last turn from **{src_label}** → **{target.title}** (embeddings updated)."

    def handle_back(_raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        prev_id = store.get_previous_topic_id()
        if not prev_id:
            return "No previous topic recorded to switch back to."
        prev_topic = store.get_topic(prev_id)
        if prev_topic is None:
            return "Previous topic no longer exists."
        last_turn = store.get_last_turn()
        if last_turn and last_turn.topic_id != prev_topic.id:
            store.move_turn(last_turn.id, prev_topic.id)
            return f"Undid switch: moved last turn back to **{prev_topic.title}**."
        store.set_active_topic_id(prev_topic.id)
        return f"Switched back to **{prev_topic.title}**."

    def handle_pin(raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        ref = (raw_args or "").strip()
        if ref:
            topic = store.resolve_topic_ref(ref)
            if topic is None:
                return f"No topic matching '{ref}'."
        else:
            active_id = store.get_active_topic_id()
            topic = store.get_topic(active_id) if active_id else None
            if topic is None:
                return "No active topic to pin yet."
        store.set_pinned_topic_id(topic.id)
        store.set_active_topic_id(topic.id)
        return f"Pinned routing to **{topic.title}**. Use `/unpin` to resume automatic routing."

    def handle_unpin(_raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        store.set_pinned_topic_id(None)
        return "Unpinned. Automatic topic routing is active again."

    def handle_merge(raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        parts = _split_args(raw_args)
        if len(parts) < 2:
            return "Usage: `/merge <source number|name> <target number|name>`"
        src = store.resolve_topic_ref(parts[0])
        dst = store.resolve_topic_ref(" ".join(parts[1:]))
        if src is None:
            return f"Source topic not found: '{parts[0]}'"
        if dst is None:
            return f"Target topic not found: '{' '.join(parts[1:])}'"
        if src.id == dst.id:
            return "Source and target are the same topic."
        ok = store.merge_topics(src.id, dst.id)
        if not ok:
            return "Merge failed."
        return f"Merged **{src.title}** into **{dst.title}**."

    def handle_rename(raw_args: str) -> str:
        engine = engine_getter()
        store = engine.get_store()
        new_title = (raw_args or "").strip()
        if not new_title:
            return "Usage: `/rename <new topic title>`"
        active_id = store.get_active_topic_id()
        if not active_id:
            return "No active topic to rename."
        updated = store.rename_topic(active_id, new_title)
        if updated is None:
            return "Active topic not found."
        return f"Renamed active topic to **{updated.title}**."

    existing_cmds: set[str] = set()
    if type(ctx).__name__ == "_EngineCollector":
        try:
            from hermes_cli.plugins import get_plugin_manager

            existing_cmds = set(getattr(get_plugin_manager(), "_plugin_commands", {}).keys())
        except Exception:
            existing_cmds = set()

    def _register(name: str, handler, *, description: str, args_hint: str = "") -> None:
        if name in existing_cmds:
            return
        if args_hint:
            ctx.register_command(name, handler, description=description, args_hint=args_hint)
        else:
            ctx.register_command(name, handler, description=description)

    _register(
        "topics",
        handle_topics,
        description="List, switch, or configure Auto-Topics",
        args_hint="[number|name|mode|verbose|status]",
    )
    _register(
        "move",
        handle_move,
        description="Move the last turn to another topic (or 'new [title]')",
        args_hint="<topic|new [title]>",
    )
    _register(
        "back",
        handle_back,
        description="Undo the last topic switch and move the last turn back",
    )
    _register(
        "pin",
        handle_pin,
        description="Pin routing to the current (or named) topic",
        args_hint="[topic]",
    )
    _register(
        "unpin",
        handle_unpin,
        description="Unpin topic routing and resume auto-sorting",
    )
    _register(
        "merge",
        handle_merge,
        description="Merge a source topic into a target topic",
        args_hint="<src> <dst>",
    )
    _register(
        "rename",
        handle_rename,
        description="Rename the active auto-topic",
        args_hint="<new title>",
    )


def _split_args(raw: str) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _render_topic_list(engine: AutoTopicsEngine) -> str:
    store = engine.get_store()
    topics = store.list_topics(limit=30)
    if not topics:
        return (
            "No auto-topics yet. Just chat normally — Hermes will organize your messages "
            "into topics automatically."
        )
    active_id = store.get_active_topic_id()
    pinned_id = store.get_pinned_topic_id()
    lines = [f"**Auto-Topics** (mode: `{store.get_mode()}`)"]
    for idx, t in enumerate(topics, 1):
        bullet = "●" if t.id == active_id else " "
        pin = " 📌" if t.id == pinned_id else ""
        turns = "1 turn" if t.turn_count == 1 else f"{t.turn_count} turns"
        age = format_age(t.updated_at)
        lines.append(f"{idx}. {bullet} **{t.title}**{pin}  ({turns} · {age})")
    lines.append("\nTip: `/topics <number>` to switch · `/move <number|new>` to refile last turn · `/pin` to lock")
    return "\n".join(lines)
