---
name: agy-subagent
description: >-
  Delegate coding, debugging, research, or adversarial review tasks to Google
  Antigravity (`agy`) as asynchronous, multi-turn subagents via the `agy-subagent`
  MCP server. Use whenever the user asks to invoke Antigravity / `agy`, spawn an
  `agy` subagent, or get an Antigravity adversarial review / second opinion.
---

# Antigravity (`agy`) Subagent Orchestration

Use the `agy-subagent` MCP server (`agy_spawn`, `agy_message`, `agy_status`,
`agy_wait`, `agy_list_jobs`, `agy_cancel`, `agy_list_models`,
`agy_list_sessions`, `agy_remove_worktree`, `agy_health`). For parallel/non-blocking
runs, delegate each `agy` call to a background `Agent` worker (e.g., `agy-worker`).

## Model & Effort Selection

- **Always honor what the user specifies in their prompt.**
  - If the user names a model (e.g. `Gemini Neon (High)` → `gemini-4-neon-high`,
    `Gemini Helium (High)` → `gemini-helium-high`, `Gemini Carbon (High)` →
    `gemini-4-carbon-high`, `Gemini Hydrogen (Medium)` → `gemini-4-hydrogen-medium`,
    `Orchestrator (Neon)` → `orchestrator` / `orchestrator-neon` / `gemini-pro-orchestrator-neon`,
    `Orchestrator (Carbon)` → `orchestrator-carbon` / `gemini-pro-orchestrator`),
    pass that exact `model` ID or alias to `agy_spawn` (and `agy_message` if overriding).
  - If unsure of exact IDs, call `agy_list_models` first (it marks `is_orchestrator` and
    `supports_effort` and returns `aliases`).
  - If the user specifies an effort level (`none`, `low`, `medium`, `high`, `xhigh`, `max`), pass it
    via `effort`. **Note:** Orchestrator models manage planning/execution internally and do not
    support `--effort` (`server.py` automatically strips `--effort` and returns a `warning` if passed).
  - If unspecified, leave `model` and `effort` omitted.

## Role Presets & Guardrails

| `role` | Use Case | `agy` Flags |
| :--- | :--- | :--- |
| `researcher` | Read-only codebase exploration | `--mode plan --sandbox` (read-only `agy-fast_fast` tools; no shell unless `allow_commands` passed) |
| `reviewer` | Adversarial code/plan review | `--mode plan --sandbox` (read-only `agy-fast_fast` tools; no shell unless `allow_commands` passed) |
| `coder` | Implementation & fixes | `--mode accept-edits --sandbox` + `proceed-in-sandbox` + all `agy-fast_fast` tools (`apply_edits`, `run_checks`) |
| `autonomous` | Full tool access | `--dangerously-skip-permissions` — **always set `worktree: true`** |

- **Never** use `role: "autonomous"` for strictly read-only reviews or research—use `reviewer` or `researcher`.
- **Worktree isolation:** Pass `worktree: true` (or a slug string) whenever running `coder` or `autonomous` in parallel. `server.py` creates `<repo_root>/.agy-worktrees/<slug>` on branch `agy/<slug>` and returns `worktree_path` and `worktree_branch`. Inspect/merge the branch before cleaning up with `agy_remove_worktree`.
- **Never** pass `timeout_seconds` unless the user explicitly asks for a cap (leaving it omitted / `0` waits until completion).
- **Recursion guard:** `server.py` sets `AGENT_BRIDGE_DEPTH` so nested `claude → agy → claude` loops are capped.

## Multi-Turn & Parallel Workflow

1. For parallel work, launch one background `Agent` (`agy-worker`) per independent task, passing `cwd`, `role`, `worktree`, `task`, and any requested `model` / `effort`.
2. Each call returns `conversation_id`, `status`, `output`, `duration_seconds`, `num_turns`, and `usage` (plus `worktree_path` / `worktree_branch` when `worktree` was enabled).
3. Resume the exact same Antigravity conversation with `agy_message(conversation_id=..., message=...)` for follow-ups, rebuttals, or follow-on edits.
4. Always verify `agy`'s review findings or worktree changes before merging or reporting success.
5. After landing or discarding a worktree branch, call `agy_remove_worktree(conversation_id=..., delete_branch=...)`.

## Detached Background Jobs (`background: true`)

- **Default (`background: false`)** inside a background `Agent` worker is most efficient (zero polling overhead).
- Use **`background: true`** on `agy_spawn` / `agy_message` for very long runs (>10–15 min), restart survival, or cancellable jobs.
- Manage detached jobs with `agy_status(job_id)`, `agy_wait(job_id, wait_seconds=300)`, `agy_list_jobs(status=...)`, and `agy_cancel(job_id)`. Prefer `agy_wait` over tight polling loops.
