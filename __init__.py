"""Auto-Topics plugin entry point for Hermes Agent."""

from __future__ import annotations

import logging

from .commands import register_commands
from .engine import (
    AutoTopicsEngine,
    RoutingBadgeRegistry,
    format_routing_badge,
    set_shared_engine,
)
from .router import AUX_TASK_KEY
from .rpc import register_rpc_methods

logger = logging.getLogger("hermes.plugins.auto_topics")


def register(ctx) -> None:
    """Register the Auto-Topics ContextEngine, auxiliary task, output badge hook, and commands."""
    # 1. Dedicated auxiliary LLM task defaulting to the provider's fast/cheap model.
    if hasattr(ctx, "register_auxiliary_task"):
        try:
            ctx.register_auxiliary_task(
                AUX_TASK_KEY,
                display_name="Auto-Topics Router",
                description=(
                    "Classifies ambiguous messages into conversation topics and generates "
                    "concise topic titles when local embeddings are uncertain."
                ),
                defaults={"prefer_fast_model": True, "timeout": 15},
            )
        except Exception as exc:
            logger.warning("Auto-Topics: could not register auxiliary task: %s", exc)

    # 2. Shared badge registry + ContextEngine instance (cloned per agent via clone_for_agent).
    badge_registry = RoutingBadgeRegistry()
    _fallback_llm = None

    def _get_llm():
        nonlocal _fallback_llm
        llm = getattr(ctx, "llm", None)
        if llm is not None:
            return llm
        if _fallback_llm is None:
            try:
                from agent.plugin_llm import PluginLlm
                _fallback_llm = PluginLlm(plugin_id="auto-topics")
            except Exception as exc:
                logger.debug("Auto-Topics: PluginLlm fallback unavailable: %s", exc)
                return None
        return _fallback_llm

    engine = AutoTopicsEngine(
        llm_getter=_get_llm,
        badge_registry=badge_registry,
    )
    set_shared_engine(engine)
    ctx.register_context_engine(engine)

    # 3. Append a compact routing badge to replies when a topic switch or new topic occurs.
    def on_transform_llm_output(response_text: str = "", session_id: str = "", **_kwargs):
        if not response_text:
            return None
        decision = badge_registry.pop(session_id)
        if decision is None:
            return None
        payload = {
            "action": decision.action,
            "topic_id": decision.topic_id,
            "topic_title": decision.topic_title,
            "method": decision.method,
        }
        try:
            if session_id and hasattr(ctx, "emit_to_session"):
                ctx.emit_to_session(session_id, "routed", payload)
        except Exception:
            pass
        try:
            import sys
            if "tui_gateway.server" in sys.modules or "hermes_cli.plugin_host_child" in sys.modules:
                from hermes_cli.plugin_events import broadcast_plugin_event
                broadcast_plugin_event("auto-topics", "routed", payload)
        except Exception:
            pass
        verbose = engine.get_store().is_verbose()
        footer = format_routing_badge(decision, verbose=verbose)
        if not footer:
            return None
        return response_text + footer

    ctx.register_hook("transform_llm_output", on_transform_llm_output)

    # 4. Conflict-free slash commands (/topics, /move, /back, /pin, /unpin, /merge, /rename).
    register_commands(ctx, lambda: engine)

    # 5. Gateway JSON-RPC methods for desktop/plugin.js (plugin.auto-topics.*).
    if hasattr(ctx, "register_rpc"):
        register_rpc_methods(ctx, lambda: engine)
