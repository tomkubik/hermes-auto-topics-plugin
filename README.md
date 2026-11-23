# Hermes Auto-Topics Plugin (`auto-topics`)

**Sessionless Hermes:** stop manually switching sessions every time a random idea pops into your head.

`auto-topics` is a `ContextEngine` plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Stay in one continuous chat stream and talk about whatever is on your mind — the plugin automatically routes each incoming message into the right ongoing topic (or creates a new one), swaps in that topic's clean conversation history before the LLM call, and shows you where it sorted your message.

## How It Works (3-Tier Router)

1. **Tier 0 — Free local guard (0 ms, $0):**
   - Pinned topics (`/pin`) stay locked.
   - Short follow-ups within 5 minutes of an active topic (`"yes"`, `"try again"`, `"make it 3pm"`) stick to the current topic immediately.
2. **Tier 1 — Local CPU ONNX embeddings (~10 ms, $0, default):**
   - Uses `fastembed` (`BAAI/bge-small-en-v1.5`, ~33 MB quantized ONNX, **CPU-only — no GPU required**).
   - High-confidence matches route directly to the matching topic; clearly unrelated messages start a new topic immediately.
   - Fails open cleanly to LLM-only routing if `fastembed` is unavailable or disabled.
3. **Tier 2 — Fast auxiliary LLM tie-breaker (~200–400 ms):**
   - Fires **only** when embedding similarity is ambiguous.
   - Registers its own auxiliary task (`auxiliary.auto_topics_router`) with `prefer_fast_model: true`, so Hermes automatically uses your provider's fast/cheap tier instead of your heavy flagship model.

## Install & Enable

```bash
# 1. Install the plugin from GitHub
hermes plugins install https://github.com/tomkubik/hermes-auto-topics-plugin

# 2. Enable the plugin (Hermes PM installs fastembed automatically)
hermes plugins enable auto-topics

# 3. Activate auto-topics as your context engine
hermes config set context.engine auto-topics
```

> **Tip:** Auto-Topics occupies `context.engine`, so it works cleanly **alongside** any memory provider (`builtin`, `mem0`, `hindsight`, `mnemosyne`, etc.).

## Hermes Desktop Pane (`desktop/plugin.js`)

The plugin bundles a native Hermes Desktop UI pane and status-bar chip:
- Shows all auto-topics as a clickable list in the left sidebar (`Auto-Topics` pane).
- Clicking any topic switches your active topic immediately and previews its recent turns.
- Includes one-click **Pin / Unpin** and a clickable **mode badge** (`hybrid` / `llm` / `off`).
- In Hermes Desktop, enable the desktop half under **Settings → Plugins** (or **Capabilities → Plugins**) after installing.

## Slash Commands

| Command | What it does |
|---|---|
| `/topics` | List all topics (active marked with `●`, turn count, last active) |
| `/topics <number\|name>` | Manually switch the active topic |
| `/topics mode <hybrid\|llm\|off>` | Switch between Hybrid (ONNX + LLM default), LLM-only, or Off |
| `/topics verbose <on\|off>` | Show the topic badge on continuing turns too (default: only on switch / new topic) |
| `/topics status` | Show router mode, local embedder status, active/pinned topic |
| `/move <number\|name>` | Move the last turn to another topic and update embeddings |
| `/move new [title]` | Split the last turn off into a brand-new topic |
| `/back` | Undo an accidental topic switch and move the last turn back |
| `/pin [topic]` | Lock routing to the current (or named) topic during focused work |
| `/unpin` | Resume automatic topic routing |
| `/merge <src> <dst>` | Merge two topics together |
| `/rename <new title>` | Rename the active topic |

## Data & Privacy

- All topic histories, summaries, and embeddings are stored locally in `$HERMES_HOME/plugin-data/auto-topics/topics.db` (profile-isolated SQLite).
- The local ONNX model is cached once in `$HERMES_HOME/plugin-data/auto-topics/models/`.
- No telemetry or external services beyond your existing Hermes LLM provider.
