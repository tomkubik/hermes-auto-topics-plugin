"""Unit and integration tests for the Auto-Topics Hermes plugin."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest

# Make Hermes core importable when running standalone pytest
HERMES_ROOT = Path(__file__).resolve().parents[3] / ".hermes" / "hermes-agent"
if HERMES_ROOT.exists() and str(HERMES_ROOT) not in sys.path:
    sys.path.insert(0, str(HERMES_ROOT))

# Load plugin as a package so relative imports work cleanly
PLUGIN_DIR = Path(__file__).resolve().parent.parent
PKG_NAME = "auto_topics_plugin"
if PKG_NAME not in sys.modules:
    pkg = types.ModuleType(PKG_NAME)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[PKG_NAME] = pkg


def _load(mod: str):
    full = f"{PKG_NAME}.{mod}"
    if full in sys.modules:
        return sys.modules[full]
    spec = importlib.util.spec_from_file_location(full, PLUGIN_DIR / f"{mod}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


store_mod = _load("store")
router_mod = _load("router")
engine_mod = _load("engine")
commands_mod = _load("commands")
rpc_mod = _load("rpc")


class FakeEmbedder:
    """Deterministic keyword-based vector embedder for fast, repeatable tests."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.calls: list[str] = []

    @property
    def is_available(self) -> bool:
        return not self.fail

    @property
    def status_text(self) -> str:
        return "fake-ready" if not self.fail else "unavailable"

    def embed(self, text: str) -> Optional[list[float]]:
        if self.fail:
            return None
        self.calls.append(text)
        t = text.lower()
        # 4 orthogonal dimensions: [robotics, cooking, networking, ambiguous]
        v = [0.0, 0.0, 0.0, 0.1]
        if any(w in t for w in ("robot", "servo", "motor", "arduino", "max")):
            v[0] = 1.0
        if any(w in t for w in ("pasta", "recipe", "dinner", "garlic", "cook")):
            v[1] = 1.0
        if any(w in t for w in ("router", "vlan", "ethernet", "switch", "wifi")):
            v[2] = 1.0
        if v[:3] == [0.0, 0.0, 0.0]:
            # Ambiguous vector with moderate similarity (~0.5) to robotics
            v = [0.5, 0.0, 0.0, 0.866]
        return v


class FakeLLM:
    def __init__(self, parsed: Optional[dict[str, Any]] = None, title: str = "Generated Title", should_raise: bool = False):
        self.parsed = parsed
        self.title = title
        self.should_raise = should_raise
        self.structured_calls: list[dict[str, Any]] = []
        self.complete_calls: list[dict[str, Any]] = []

    def complete(self, **kwargs):
        self.complete_calls.append(kwargs)
        if self.should_raise:
            raise RuntimeError("boom")
        return SimpleNamespace(text=self.title)

    def complete_structured(self, **kwargs):
        self.structured_calls.append(kwargs)
        if self.should_raise:
            raise RuntimeError("boom")
        return SimpleNamespace(parsed=self.parsed, text=str(self.parsed))


def test_store_crud_move_and_merge(tmp_path):
    store = store_mod.TopicStore(tmp_path / "topics.db")
    t1 = store.create_topic("Robotics", centroid=[1.0, 0.0, 0.0])
    t2 = store.create_topic("Cooking", centroid=[0.0, 1.0, 0.0])

    turn = store.append_turn(
        t1.id,
        session_id="s1",
        user_text="How do I make pesto pasta?",
        assistant_text="Blend basil, pine nuts, garlic, parmesan, and olive oil.",
        messages=[
            {"role": "user", "content": "How do I make pesto pasta?"},
            {"role": "assistant", "content": "Blend basil, pine nuts, garlic, parmesan, and olive oil."},
        ],
        embedding=[0.0, 1.0, 0.0],
    )
    assert store.get_topic(t1.id).turn_count == 1
    assert store.get_topic(t2.id).turn_count == 0

    moved = store.move_turn(turn.id, t2.id)
    assert moved == (t1.id, t2.id)
    assert store.get_topic(t1.id).turn_count == 0
    assert store.get_topic(t2.id).turn_count == 1
    assert store.resolve_topic_ref("cook").id == t2.id

    assert store.merge_topics(t1.id, t2.id) is True
    assert store.get_topic(t1.id) is None
    assert store.get_topic(t2.id).turn_count == 1


def test_three_tier_routing_embeddings_and_llm_tiebreaker(tmp_path):
    store = store_mod.TopicStore(tmp_path / "topics.db")
    embedder = FakeEmbedder()
    llm = FakeLLM(title="Fighting Robots")
    router = router_mod.TopicRouter(store, embedder, llm_getter=lambda: llm)

    # 1. Bootstrap first topic
    d1 = router.route("Let's plan Max's fighting robot chassis and servo motors.")
    assert d1.action == "new"
    assert d1.method == "bootstrap"
    assert d1.topic_title == "Fighting Robots"
    store.append_turn(
        d1.topic_id, session_id="s1", user_text="robot", assistant_text="ok",
        messages=[{"role": "user", "content": "robot"}, {"role": "assistant", "content": "ok"}],
        embedding=d1.embedding,
    )
    store.set_active_topic_id(d1.topic_id)

    # 2. Short continuation sticks via Tier 0 heuristic (0 LLM calls)
    before_llm = len(llm.structured_calls)
    d2 = router.route("yes make it bigger")
    assert d2.action == "continue"
    assert d2.method == "heuristic"
    assert d2.topic_id == d1.topic_id
    assert len(llm.structured_calls) == before_llm

    # 3. Clearly unrelated topic creates new topic via Tier 1 embeddings (0 structured LLM calls)
    llm.title = "Dinner Recipes"
    d3 = router.route("Give me a quick weeknight garlic pasta recipe for dinner tonight.")
    assert d3.action == "new"
    assert d3.method == "embedding"
    assert d3.topic_id != d1.topic_id
    store.append_turn(
        d3.topic_id, session_id="s1", user_text="pasta", assistant_text="boil",
        messages=[{"role": "user", "content": "pasta"}, {"role": "assistant", "content": "boil"}],
        embedding=d3.embedding,
    )
    store.set_active_topic_id(d3.topic_id)

    # 4. Clear switch back to robotics via Tier 1 embeddings (0 structured LLM calls)
    d4 = router.route("Actually let's check what brushless motor and servo torque Max needs for the robot.")
    assert d4.action == "switch"
    assert d4.method == "embedding"
    assert d4.topic_id == d1.topic_id
    assert len(llm.structured_calls) == 0
    store.set_active_topic_id(d4.topic_id)

    # 5. Ambiguous message falls through to Tier 2 ctx.llm.complete_structured
    llm.parsed = {"action": "switch", "topic_id": d3.topic_id, "title": ""}
    d5 = router.route("Can you remind me what temperature we talked about setting earlier today?")
    assert d5.action == "switch"
    assert d5.method == "llm"
    assert d5.topic_id == d3.topic_id
    assert len(llm.structured_calls) == 1
    assert llm.structured_calls[0]["task"] == router_mod.AUX_TASK_KEY


def test_engine_select_context_tool_loop_and_clone(tmp_path):
    embedder = FakeEmbedder()
    llm = FakeLLM(title="Home Network")
    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=embedder,
        llm_getter=lambda: llm,
    )
    engine.on_session_start("sess_1")

    # Turn 1: Networking
    sys_msg = {"role": "system", "content": "You are Hermes."}
    req1 = [sys_msg, {"role": "user", "content": "Help me configure VLANs on my ethernet switch and router."}]
    sel1 = engine.select_context(req1)
    assert sel1 is not None
    assert sel1[0]["role"] == "system"
    assert sel1[-1]["role"] == "user"

    # Simulate tool loop iteration 2 within the SAME turn — must keep in-flight tool messages!
    req1_iter2 = [
        sys_msg,
        {"role": "user", "content": "Help me configure VLANs on my ethernet switch and router."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
    sel1_iter2 = engine.select_context(req1_iter2)
    assert sel1_iter2 is not None
    assert len(sel1_iter2) == 4
    assert sel1_iter2[-1]["role"] == "tool"

    # Complete turn 1 (with routing footer that should be stripped before storing)
    engine.on_turn_complete([
        *req1,
        {"role": "assistant", "content": "Set VLAN 10 for LAN.\n\n---\n*✦ New topic: **Home Network***"},
    ])

    # Turn 2: Completely different topic (Cooking) — networking history must NOT leak into Cooking!
    llm.title = "Garlic Pasta"
    req2 = [
        sys_msg,
        {"role": "user", "content": "Help me configure VLANs on my ethernet switch and router."},
        {"role": "assistant", "content": "Set VLAN 10 for LAN."},
        {"role": "user", "content": "Completely unrelated: give me a fast garlic pasta recipe for dinner."},
    ]
    sel2 = engine.select_context(req2)
    assert sel2 is not None
    # Only system + new cooking user prompt (VLAN history isolated out!)
    assert len(sel2) == 2
    assert "pasta" in sel2[-1]["content"]
    engine.on_turn_complete([*sel2, {"role": "assistant", "content": "Saute garlic in olive oil."}])

    # Turn 3: Jump back to Networking — VLAN history MUST come back, pasta must disappear!
    req3 = [
        sys_msg,
        {"role": "user", "content": "Give me a fast garlic pasta recipe."},
        {"role": "assistant", "content": "Saute garlic in olive oil."},
        {"role": "user", "content": "Back to the ethernet router: should VLAN 20 be for IoT devices?"},
    ]
    sel3 = engine.select_context(req3)
    assert sel3 is not None
    joined = " ".join(m.get("content", "") for m in sel3)
    assert "VLAN 10" in joined
    assert "garlic" not in joined

    # clone_for_agent works without deepcopy failure
    cloned = engine.clone_for_agent()
    assert cloned is not engine
    assert cloned.name == "auto-topics"
    assert cloned.get_store().list_topics()


def test_slash_commands_flow(tmp_path):
    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=FakeEmbedder(),
        llm_getter=lambda: FakeLLM(title="Topic A"),
    )
    registered: dict[str, Any] = {}

    class FakeCtx:
        def register_command(self, name, handler, **_kwargs):
            registered[name] = handler

    commands_mod.register_commands(FakeCtx(), lambda: engine)
    assert set(registered) == {"topics", "move", "back", "pin", "unpin", "merge", "rename"}

    store = engine.get_store()
    t1 = store.create_topic("Robotics")
    t2 = store.create_topic("Cooking")
    store.append_turn(
        t1.id, session_id="s1", user_text="pasta", assistant_text="boil",
        messages=[{"role": "user", "content": "pasta"}, {"role": "assistant", "content": "boil"}],
    )
    store.set_active_topic_id(t1.id)

    assert "Robotics" in registered["topics"]("")
    assert "Cooking" in registered["move"]("Cooking")
    assert store.get_topic(t2.id).turn_count == 1
    assert "Pinned" in registered["pin"]("")
    assert store.get_pinned_topic_id() == t2.id
    assert "Unpinned" in registered["unpin"]("")
    assert "Renamed" in registered["rename"]("Italian Food")
    assert store.get_topic(t2.id).title == "Italian Food"
    assert "llm" in registered["topics"]("mode llm")
    assert store.get_mode() == "llm"


def test_desktop_rpc_methods(tmp_path):
    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=FakeEmbedder(),
        llm_getter=lambda: FakeLLM(title="Topic A"),
    )
    methods: dict[str, Any] = {}

    class FakeCtx:
        def register_rpc(self, name, handler):
            methods[name] = handler

    rpc_mod.register_rpc_methods(FakeCtx(), lambda: engine)
    assert set(methods) == {
        "list",
        "switch",
        "pin",
        "set_mode",
        "set_verbose",
        "rename",
        "turns",
        "delete",
        "route",
        "bind_session",
    }

    store = engine.get_store()
    t1 = store.create_topic("Robotics")
    t2 = store.create_topic("Cooking")
    store.append_turn(
        t1.id, session_id="s1", user_text="servo torque?", assistant_text="Use 20kg-cm.",
        messages=[
            {"role": "user", "content": "servo torque?"},
            {"role": "assistant", "content": "Use 20kg-cm."},
        ],
    )

    listed = methods["list"]({})
    assert len(listed["topics"]) == 2

    switched = methods["switch"]({"topic_id": t1.id})
    assert switched["ok"] is True
    assert switched["active_topic_id"] == t1.id

    pinned = methods["pin"]({"topic_id": t1.id})
    assert pinned["pinned"] is True
    assert pinned["pinned_topic_id"] == t1.id

    turns = methods["turns"]({"topic_id": t1.id, "limit": 5})
    assert turns["ok"] is True
    assert turns["turns"][0]["user"] == "servo torque?"
    assert turns["turns"][0]["assistant"] == "Use 20kg-cm."

    mode_res = methods["set_mode"]({"mode": "llm"})
    assert mode_res["mode"] == "llm"

    verbose_res = methods["set_verbose"]({"verbose": True})
    assert verbose_res["verbose"] is True

    ren_res = methods["rename"]({"topic_id": t1.id, "title": "Combat Robotics"})
    assert ren_res["ok"] is True
    assert any(t["title"] == "Combat Robotics" for t in ren_res["topics"])

    del_res = methods["delete"]({"topic_id": t2.id})
    assert del_res["ok"] is True
    assert len(del_res["topics"]) == 1


def test_internal_prompt_filtering_and_crisp_titles(tmp_path):
    assert router_mod.is_internal_system_prompt(
        "Review the conversation above and update the skill library. Be ACTIVE"
    )
    assert router_mod.is_internal_system_prompt(
        "Review the conversation above and consider saving to memory if appropriate."
    )
    assert not router_mod.is_internal_system_prompt(
        "How do I configure Intel Ethernet on Omarchy?"
    )

    cleaned = router_mod.clean_user_text(
        "[System: The active model for this chat has changed to gemini-4]\n\nFix Intel Ethernet card"
    )
    assert cleaned == "Fix Intel Ethernet card"

    title = router_mod.derive_fallback_title(
        "Please help me fix the Intel Ethernet card on Omarchy Linux"
    )
    assert 1 <= len(title.split()) <= 4
    assert len(title) <= 36

    assert router_mod.sanitize_title("fix intel ethernet pr now please") == "Fix Intel Ethernet PR"

    # Engine must skip internal review prompts completely
    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=FakeEmbedder(),
        llm_getter=lambda: FakeLLM(title="Intel Ethernet Fix"),
    )
    engine.on_session_start("sess_filter")
    sys_msg = {"role": "system", "content": "You are Hermes."}
    review_req = [
        sys_msg,
        {"role": "user", "content": "Review the conversation above and update the skill library."},
    ]
    assert engine.select_context(review_req) is None
    engine.on_turn_complete([*review_req, {"role": "assistant", "content": "Updated skill."}])
    assert engine.get_store().list_topics() == []


def test_fail_open_without_llm_creates_new_topic_when_dissimilar(tmp_path):
    store = store_mod.TopicStore(tmp_path / "topics.db")
    embedder = FakeEmbedder()
    router = router_mod.TopicRouter(store, embedder, llm_getter=lambda: None)

    d1 = router.route("Help me configure VLANs on my ethernet switch and router.")
    store.append_turn(
        d1.topic_id,
        session_id="s1",
        user_text="vlan router",
        assistant_text="ok",
        messages=[{"role": "user", "content": "vlan router"}, {"role": "assistant", "content": "ok"}],
        embedding=d1.embedding,
    )
    store.set_active_topic_id(d1.topic_id)

    # Ambiguous (~0.58) with no LLM should create a new topic instead of dumping into active
    d2 = router.route("Can you remind me what temperature we talked about setting earlier today?")
    assert d2.action == "new"
    assert d2.topic_id != d1.topic_id


def test_one_topic_one_session_routing_and_passthrough(tmp_path):
    import sqlite3

    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir()
    state_db = hermes_home / "state.db"
    with sqlite3.connect(str(state_db)) as conn:
        conn.execute(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'desktop',
                parent_session_id TEXT,
                started_at REAL NOT NULL DEFAULT 0,
                message_count INTEGER NOT NULL DEFAULT 0,
                title TEXT,
                title_source TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                hidden INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO sessions(id, source, started_at, message_count, title) VALUES('chat_net', 'desktop', 1.0, 2, 'Old Title')"
        )
        conn.execute(
            "INSERT INTO sessions(id, source, started_at, message_count, title) VALUES('chat_cook', 'desktop', 2.0, 0, '')"
        )

    llm = FakeLLM(title="Home Network")
    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=FakeEmbedder(),
        llm_getter=lambda: llm,
    )
    engine.on_session_start("chat_net", hermes_home=str(hermes_home))

    # 1. Pre-submit from blank New Chat ("") creates topic, returns action='new', session_id=None
    r1 = engine.route_pre_submit("Help me configure VLANs on my ethernet switch and router.", session_id="")
    assert r1.action == "new"
    assert r1.session_id is None
    assert r1.topic_title == "Home Network"

    # 2. When Hermes runs turn 1 in newly minted 'chat_net', select_context reuses pre-route,
    #    binds topic -> 'chat_net', syncs title into state.db, and passes native messages through!
    sys_msg = {"role": "system", "content": "You are Hermes."}
    turn1_msgs = [sys_msg, {"role": "user", "content": "Help me configure VLANs on my ethernet switch and router."}]
    sel1 = engine.select_context(turn1_msgs)
    assert sel1 == turn1_msgs

    bound = engine.get_store().get_topic(r1.topic_id)
    assert bound is not None and bound.session_id == "chat_net"
    with sqlite3.connect(str(state_db)) as conn:
        title_row = conn.execute("SELECT title, title_source FROM sessions WHERE id = 'chat_net'").fetchone()
    assert title_row == ("Home Network", "auto_topics")

    engine.on_turn_complete([*turn1_msgs, {"role": "assistant", "content": "Use VLAN 10."}])

    # 3. Typing an unrelated cooking prompt while viewing 'chat_net' routes to a brand-new chat (session_id=None)
    llm.title = "Garlic Pasta"
    r2 = engine.route_pre_submit(
        "Give me a quick weeknight garlic pasta recipe for dinner tonight.",
        session_id="chat_net",
    )
    assert r2.action == "new"
    assert r2.session_id is None
    assert r2.topic_id != r1.topic_id

    # Desktop opens 'chat_cook' and submits there:
    engine.on_session_start("chat_cook", hermes_home=str(hermes_home))
    turn2_msgs = [sys_msg, {"role": "user", "content": "Give me a quick weeknight garlic pasta recipe for dinner tonight."}]
    sel2 = engine.select_context(turn2_msgs)
    assert sel2 == turn2_msgs
    engine.on_turn_complete([*turn2_msgs, {"role": "assistant", "content": "Boil pasta and saute garlic."}])
    assert engine.get_store().get_topic(r2.topic_id).session_id == "chat_cook"

    # 4. Typing a networking follow-up while still in 'chat_cook' switches back to 'chat_net'!
    r3 = engine.route_pre_submit(
        "Back to the ethernet router: should VLAN 20 be isolated for IoT?",
        session_id="chat_cook",
    )
    assert r3.action == "switch"
    assert r3.topic_id == r1.topic_id
    assert r3.session_id == "chat_net"


def test_hermes_v1_compat_unique_titles_status_reset_and_clone(tmp_path):
    import sqlite3

    hermes_home = tmp_path / "hermes_home"
    hermes_home.mkdir()
    state_db = hermes_home / "state.db"
    with sqlite3.connect(str(state_db)) as conn:
        conn.execute(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL DEFAULT 'desktop',
                title TEXT,
                title_source TEXT
            )
            """
        )
        conn.execute("CREATE UNIQUE INDEX idx_sessions_title_unique ON sessions(title) WHERE title IS NOT NULL")
        conn.execute("INSERT INTO sessions(id, title, title_source) VALUES('s1', 'Home Network', 'auto_topics')")
        conn.execute("INSERT INTO sessions(id, title, title_source) VALUES('s2', '', '')")

    assert router_mod.write_hermes_session_title(hermes_home, "s2", "Home Network") is True
    with sqlite3.connect(str(state_db)) as conn:
        row = conn.execute("SELECT title, title_source FROM sessions WHERE id = 's2'").fetchone()
    assert row == ("Home Network (2)", "auto_topics")

    engine = engine_mod.AutoTopicsEngine(
        db_path=tmp_path / "topics.db",
        embedder=FakeEmbedder(),
        context_length=100_000,
    )
    engine.threshold_tokens_cap = 50_000
    engine.model_thresholds = {"gemini": 0.8}
    engine._config_threshold_percent = 0.7
    engine.update_from_response({"prompt_tokens": 25_000, "completion_tokens": 500})
    engine.compression_count = 2

    status = engine.get_status()
    assert status["usage_percent"] == 25.0
    assert status["compression_count"] == 2

    clone = engine.clone_for_agent()
    assert clone.threshold_tokens_cap == 50_000
    assert clone.model_thresholds == {"gemini": 0.8}
    assert clone._config_threshold_percent == 0.7

    engine.on_session_reset()
    assert engine.last_prompt_tokens == 0
    assert engine.compression_count == 0
