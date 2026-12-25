# Claude Code → Antigravity Subagent Bridge (`claudecode-agy-subagent`)

Zero-dependency Python stdio MCP server that lets **Claude Code** spawn, parallelize, and resume **Google Antigravity (`agy`)** subagents with role presets, prompt-driven model/effort selection, automatic git worktree isolation, and a recursion guard.

## Features

- **Role presets**:
  - `researcher` — Read-only exploration (`--mode plan --sandbox`; no shell commands)
  - `reviewer` — Adversarial critique (`--mode plan --sandbox`; no shell commands)
  - `coder` — Implementation (`--mode accept-edits --sandbox` with `toolPermission: "proceed-in-sandbox"` and all `agy-fast_fast` tools allowed)
  - `autonomous` — Full tool access (`--dangerously-skip-permissions`; pair with `worktree: true`)
- **Automatic git worktree creation & cleanup**:
  - Passing `worktree: true` (or a slug string) to `agy_spawn` creates `<repo_root>/.agy-worktrees/<slug>` on branch `agy/<slug>`, runs `agy` inside that worktree, and returns `worktree_path` / `worktree_branch`.
  - Clean up finished worktrees with `agy_remove_worktree(conversation_id, delete_branch=..., force=...)`.
- **Scoped headless permissions**: Automatically passes per-session `--settings` so headless `agy` runs don't abort on soft-denied tools:
  - `researcher` / `reviewer`: allows read-only `agy-fast_fast` search/outline/slice tools, denies `apply_edits` / `run_checks`, and instructs the model not to call shell commands (pass `allow_commands` if a review explicitly needs e.g. `["git"]`).
  - `coder`: runs with `--sandbox`, `toolPermission: "proceed-in-sandbox"`, and allows all `agy-fast_fast` tools (`batch_search`, `quick_outline`, `read_slices`, `apply_edits`, `run_checks`).
  - Pass `allow_mcp_tools` or `allow_commands` to grant additional per-run `mcp(...)` / `command(...)` rules.
- **Prompt-driven model, Orchestrator & effort selection**:
  - Passes `--model` and `--effort` (`none`, `low`, `medium`, `high`, `xhigh`, `max`) straight through and persists them in `.sessions.json` for `agy_message`.
  - First-class **Orchestrator** support with aliases `orchestrator` / `orchestrator-neon` (`gemini-pro-orchestrator-neon`) and `orchestrator-carbon` (`gemini-pro-orchestrator`). Because Orchestrator models reject `--effort`, `server.py` strips `--effort` automatically (returning a `warning` if explicitly requested, and clearing inherited `effort` when switching mid-session).
  - `agy_list_models()` dynamically parses `agy models` and returns `aliases`, `is_orchestrator`, and `supports_effort`.
- **Optional detached background jobs**: Keep default `background: false` inside a background `Agent` worker for zero polling overhead. For long/restart-safe/cancellable runs, pass `background: true` to `agy_spawn`/`agy_message` and manage with `agy_status`, `agy_wait`, `agy_list_jobs`, and `agy_cancel` (plain JSON output + `.jobs/<job_id>/` state; survives MCP restarts).
- **No artificial timeouts**: Always passes `--print-timeout 0s` unless a positive `timeout_seconds` is explicitly provided.
- **Recursion guard**: Tracks `AGENT_BRIDGE_DEPTH` (default max `AGENT_BRIDGE_MAX_DEPTH=1`) to prevent infinite `claude → agy → claude` loops.
- **Multi-turn resumption**: Every `agy_spawn` returns a `conversation_id` resumable via `agy_message` (`--conversation <id>`).

## Installation

1. Clone:
   ```bash
   git clone https://github.com/kailashrs/claudecode-agy-subagent.git ~/.claude/mcp-servers/agy-subagent
   ```
2. Register in Claude Code:
   ```bash
   claude mcp add --scope user agy-subagent -- python3 ~/.claude/mcp-servers/agy-subagent/server.py
   ```
3. (Optional) Link the skill and worker agent:
   ```bash
   ln -s ~/.claude/mcp-servers/agy-subagent/skills/agy-subagent ~/.claude/skills/agy-subagent
   mkdir -p ~/.claude/agents
   ln -s ~/.claude/mcp-servers/agy-subagent/agents/agy-worker.md ~/.claude/agents/agy-worker.md
   ```
4. (Optional) If `agy` is in a non-standard location, pass `-e AGY_BIN=/path/to/agy` when running `claude mcp add`.

## MCP Tools

- `agy_spawn(task, cwd, role="reviewer", worktree=False, model=None, effort=None, add_dirs=None, allow_mcp_tools=None, background=False, timeout_seconds=0)`
- `agy_message(conversation_id, message, cwd=None, role=None, model=None, effort=None, allow_mcp_tools=None, background=False, timeout_seconds=0)`
- `agy_status(job_id)`
- `agy_wait(job_id, wait_seconds=300)`
- `agy_list_jobs(status=None, limit=20)`
- `agy_cancel(job_id, force=False)`
- `agy_list_models()`
- `agy_list_sessions(limit=20)`
- `agy_remove_worktree(conversation_id, delete_branch=False, force=False)`
- `agy_health()`

## Tests

```bash
python3 -m unittest discover -s . -p "test_*.py" -v
```
