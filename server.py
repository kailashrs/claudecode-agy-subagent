#!/usr/bin/env python3
"""Stdio MCP server exposing Google Antigravity (`agy`) as resumable, role-scoped subagents."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SERVER_NAME = "agy-subagent"
SERVER_VERSION = "1.3.1"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_STORED_SESSIONS = 100
WORKTREES_DIRNAME = ".agy-worktrees"
SESSIONS_PATH = Path(__file__).resolve().parent / ".sessions.json"
JOBS_DIR = Path(__file__).resolve().parent / ".jobs"
JOB_STATUS_VALUES: tuple[str, ...] = ("running", "completed", "failed", "cancelled")
EFFORT_LEVELS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
MODEL_ALIASES: dict[str, str] = {
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-carbon": "gemini-pro-orchestrator",
}
DEFAULT_MAX_BRIDGE_DEPTH = 1
READONLY_MCP_ALLOW: tuple[str, ...] = (
    "mcp(agy-fast_fast/batch_search)",
    "mcp(agy-fast_fast/quick_outline)",
    "mcp(agy-fast_fast/read_slices)",
)
READONLY_MCP_DENY: tuple[str, ...] = (
    "mcp(agy-fast_fast/apply_edits)",
    "mcp(agy-fast_fast/run_checks)",
)
CODER_MCP_ALLOW: tuple[str, ...] = (
    *READONLY_MCP_ALLOW,
    "mcp(agy-fast_fast/apply_edits)",
    "mcp(agy-fast_fast/run_checks)",
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
MODEL_LINE_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._:-]*)(?:\t|\s{2,})(.+)$")
SLUG_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9._-]+")

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "researcher": {
        "description": "Read-only codebase exploration using `--mode plan --sandbox`.",
        "flags": ["--mode", "plan", "--sandbox"],
        "preamble": (
            "[ROLE: CODEBASE RESEARCHER]\n"
            "Explore the codebase read-only. Cite exact file paths, symbol names, "
            "and line numbers for everything you observe. Do not modify files or speculate. "
            "IMPORTANT: Do NOT call run_command/Bash/python scripts — shell commands are "
            "soft-denied in headless read-only mode and abort the entire run. Use only "
            "built-in file read/search tools and mcp_agy-fast_fast_{batch_search,quick_outline,read_slices}. "
            "Do not delegate back to Claude Code unless explicitly instructed."
        ),
    },
    "reviewer": {
        "description": "Read-only adversarial reviewer using `--mode plan --sandbox`.",
        "flags": ["--mode", "plan", "--sandbox"],
        "preamble": (
            "[ROLE: ADVERSARIAL REVIEWER]\n"
            "Critically audit the target for bugs, race conditions, security flaws, "
            "edge cases, and hidden assumptions. Do not give generic praise. "
            "Cite exact file paths and line numbers for every finding, ranked by severity. "
            "IMPORTANT: Do NOT call run_command/Bash/python scripts — shell commands are "
            "soft-denied in headless read-only mode and abort the entire run. Use only "
            "built-in file read/search tools and mcp_agy-fast_fast_{batch_search,quick_outline,read_slices}. "
            "Do not modify files or delegate back to Claude Code unless explicitly instructed."
        ),
    },
    "coder": {
        "description": "Implementation subagent using `--mode accept-edits --sandbox` with `proceed-in-sandbox` and agy-fast tools.",
        "flags": ["--mode", "accept-edits", "--sandbox"],
        "preamble": (
            "[ROLE: IMPLEMENTATION SUBAGENT]\n"
            "Implement the requested changes cleanly, run relevant tests to verify, "
            "and report modified files, test results, and any remaining caveats. "
            "Do not delegate back to Claude Code unless explicitly instructed."
        ),
    },
    "autonomous": {
        "description": "Full-access subagent using `--dangerously-skip-permissions`. Pair with worktree=true.",
        "flags": ["--dangerously-skip-permissions"],
        "preamble": (
            "[ROLE: AUTONOMOUS SUBAGENT]\n"
            "Complete the task end-to-end, verify with builds/tests, and report "
            "exact files changed and command outcomes. "
            "Do not delegate back to Claude Code unless explicitly instructed."
        ),
    },
}


def find_agy_binary() -> str | None:
    """Locate the Antigravity CLI (`agy`) binary."""
    env_bin = os.environ.get("AGY_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    on_path = shutil.which("agy")
    if on_path:
        return on_path

    home = Path.home()
    candidates = [
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
        home / ".antigravity" / "antigravity" / "bin" / "agy",
        home / ".local" / "bin" / "agy",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def missing_agy_error() -> str:
    return (
        "Antigravity CLI (`agy`) was not found on PATH or standard install locations "
        "(/opt/homebrew/bin/agy, /usr/local/bin/agy, ~/.antigravity/antigravity/bin/agy, ~/.local/bin/agy).\n"
        "Ensure Antigravity CLI is installed and authenticated, or set AGY_BIN in your MCP server env."
    )


def _normalize_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _validate_effort(effort: str | None) -> str | None:
    if effort is None:
        return None
    if effort not in EFFORT_LEVELS:
        raise ValueError(f"Unknown effort {effort!r}. Valid levels: {', '.join(EFFORT_LEVELS)}")
    return effort


def _resolve_model(model: str | None) -> str | None:
    normalized = _normalize_optional_str(model)
    if normalized is None:
        return None
    return MODEL_ALIASES.get(normalized.lower(), normalized)


def _is_orchestrator_model(model: str | None) -> bool:
    return bool(model and model.startswith("gemini-pro-orchestrator"))


def _resolve_model_and_effort(
    model: str | None,
    effort: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve model aliases and strip `--effort` for Orchestrator models (which reject it)."""
    resolved_model = _resolve_model(model)
    validated_effort = _validate_effort(_normalize_optional_str(effort))
    warning: str | None = None
    if _is_orchestrator_model(resolved_model) and validated_effort is not None:
        warning = (
            f"Ignored effort={validated_effort!r}: Orchestrator model {resolved_model!r} "
            "manages planning/execution internally and does not support --effort."
        )
        validated_effort = None
    return resolved_model, validated_effort, warning


def _check_bridge_depth() -> tuple[int, str | None]:
    raw_depth = os.environ.get("AGENT_BRIDGE_DEPTH", "0")
    raw_max = os.environ.get("AGENT_BRIDGE_MAX_DEPTH", str(DEFAULT_MAX_BRIDGE_DEPTH))
    try:
        depth = max(0, int(raw_depth))
    except ValueError:
        depth = 0
    try:
        max_depth = max(1, int(raw_max))
    except ValueError:
        max_depth = DEFAULT_MAX_BRIDGE_DEPTH
    if depth >= max_depth:
        return (
            depth,
            f"Agent bridge recursion limit reached (AGENT_BRIDGE_DEPTH={depth}, "
            f"AGENT_BRIDGE_MAX_DEPTH={max_depth}). Refusing to spawn nested `agy` session.",
        )
    return depth, None


def _sanitize_worktree_slug(raw: str) -> str:
    cleaned = SLUG_SANITIZE_RE.sub("-", raw.strip()).strip("-._")
    return cleaned[:64] or uuid.uuid4().hex[:8]


def create_git_worktree(repo_cwd: str, role: str, worktree: bool | str) -> dict[str, str]:
    """Create an isolated git worktree under `<repo_root>/.agy-worktrees/<slug>` on branch `agy/<slug>`."""
    top = subprocess.run(
        ["git", "-C", repo_cwd, "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if top.returncode != 0:
        raise ValueError(
            f"`worktree` requested, but {repo_cwd!r} is not inside a git repository: "
            f"{(top.stderr or top.stdout).strip()}"
        )
    repo_root = Path(top.stdout.strip()).resolve()
    slug = (
        _sanitize_worktree_slug(worktree)
        if isinstance(worktree, str) and worktree.strip()
        else f"{role}-{uuid.uuid4().hex[:8]}"
    )
    worktrees_dir = repo_root / WORKTREES_DIRNAME
    worktrees_dir.mkdir(parents=True, exist_ok=True)
    worktree_path = worktrees_dir / slug
    branch_name = f"agy/{slug}"

    add = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "-b", branch_name, str(worktree_path), "HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if add.returncode != 0:
        raise RuntimeError(
            f"Failed to create git worktree at {worktree_path} (branch {branch_name}): "
            f"{(add.stderr or add.stdout).strip()}"
        )

    return {
        "repo_root": str(repo_root),
        "worktree_path": str(worktree_path),
        "worktree_branch": branch_name,
    }


def load_sessions() -> dict[str, dict[str, Any]]:
    if not SESSIONS_PATH.exists():
        return {}
    try:
        data = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def save_sessions(sessions: dict[str, dict[str, Any]]) -> None:
    if len(sessions) > MAX_STORED_SESSIONS:
        ordered = sorted(
            sessions.items(),
            key=lambda kv: kv[1].get("updated_at", kv[1].get("created_at", 0)),
            reverse=True,
        )[:MAX_STORED_SESSIONS]
        sessions = dict(ordered)
    _atomic_write_json(SESSIONS_PATH, sessions)


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_tail(path: Path, max_chars: int = 1500) -> str:
    if not path.exists():
        return ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        return content[-max_chars:] if len(content) > max_chars else content
    except Exception:
        return ""


def _start_detached_job(
    *,
    cmd: list[str],
    cwd: str,
    bridge_depth: int,
    timeout_seconds: int,
    meta: dict[str, Any],
    session_meta: dict[str, Any],
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    now = time.time()
    job_meta = dict(meta)
    job_meta.update(
        {
            "job_id": job_id,
            "status": "running",
            "pid": None,
            "runner_pid": None,
            "created_at": now,
            "started_at": now,
            "finished_at": None,
            "exit_code": None,
        }
    )
    _atomic_write_json(job_dir / "meta.json", job_meta)
    _atomic_write_json(
        job_dir / "job.json",
        {
            "job_id": job_id,
            "cmd": cmd,
            "cwd": cwd,
            "env_overrides": {"AGENT_BRIDGE_DEPTH": str(bridge_depth + 1)},
            "timeout_seconds": timeout_seconds,
            "sessions_path": str(SESSIONS_PATH),
            "session_meta": session_meta,
        },
    )

    runner = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--run-job", str(job_dir)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    job_meta["runner_pid"] = runner.pid
    _atomic_write_json(job_dir / "meta.json", job_meta)

    resp: dict[str, Any] = {
        "ok": True,
        "background": True,
        "job_id": job_id,
        "runner_pid": runner.pid,
        "status": "running",
        "role": job_meta.get("role"),
        "cwd": cwd,
    }
    for key in (
        "conversation_id",
        "model",
        "effort",
        "warning",
        "worktree_path",
        "worktree_branch",
        "repo_root",
    ):
        if key in job_meta and job_meta[key] is not None:
            resp[key] = job_meta[key]
    return resp


def run_detached_job(job_dir: Path) -> None:
    """Worker entrypoint executed in a detached session to supervise one `agy` run."""
    global SESSIONS_PATH
    job_spec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    if job_spec.get("sessions_path"):
        SESSIONS_PATH = Path(job_spec["sessions_path"])
    meta_path = job_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    stdout_path = job_dir / "stdout.json"
    stderr_path = job_dir / "stderr.log"
    timeout_seconds = int(job_spec.get("timeout_seconds") or 0)
    effective_timeout = timeout_seconds if timeout_seconds > 0 else None

    meta["runner_pid"] = os.getpid()
    _atomic_write_json(meta_path, meta)

    env = dict(os.environ)
    for k, v in (job_spec.get("env_overrides") or {}).items():
        env[str(k)] = str(v)

    returncode = -1
    error_msg: str | None = None
    try:
        with (
            stdout_path.open("w", encoding="utf-8") as stdout_f,
            stderr_path.open("w", encoding="utf-8") as stderr_f,
        ):
            proc = subprocess.Popen(
                job_spec["cmd"],
                stdin=subprocess.DEVNULL,
                stdout=stdout_f,
                stderr=stderr_f,
                cwd=job_spec["cwd"],
                env=env,
                text=True,
            )
            meta["pid"] = proc.pid
            _atomic_write_json(meta_path, meta)
            try:
                returncode = proc.wait(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                returncode = proc.wait()
                error_msg = f"Antigravity timed out after {effective_timeout}s"
    except Exception as exc:
        error_msg = str(exc)

    parsed = parse_agy_json_output(
        stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    )
    stderr_text = (
        ANSI_ESCAPE_RE.sub("", stderr_path.read_text(encoding="utf-8", errors="replace")).strip()
        if stderr_path.exists()
        else ""
    )

    latest_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else meta
    session_meta = dict(job_spec.get("session_meta") or {})
    conversation_id = parsed.get("conversation_id") or latest_meta.get("conversation_id") or session_meta.get("conversation_id") or ""
    if conversation_id:
        session_meta["conversation_id"] = conversation_id
        session_meta["updated_at"] = time.time()
        record_session(conversation_id, session_meta)

    if latest_meta.get("status") == "cancelled":
        return

    latest_meta["conversation_id"] = conversation_id
    latest_meta["exit_code"] = returncode
    latest_meta["finished_at"] = time.time()
    status = parsed.get("status")
    ok = error_msg is None and returncode == 0 and status in (None, "SUCCESS")
    latest_meta["status"] = "completed" if ok else "failed"
    if error_msg:
        latest_meta["error"] = error_msg
    elif not ok and stderr_text:
        latest_meta["stderr_tail"] = stderr_text[-1500:]
    _atomic_write_json(meta_path, latest_meta)


def _read_job_status(job_id: str) -> dict[str, Any]:
    job_dir = JOBS_DIR / job_id
    meta_path = job_dir / "meta.json"
    if not meta_path.exists():
        return {"ok": False, "error": f"Unknown job_id: {job_id!r}"}

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    status = meta.get("status", "unknown")
    if status == "running":
        runner_pid = meta.get("runner_pid")
        child_pid = meta.get("pid")
        if not (_is_pid_alive(runner_pid) or _is_pid_alive(child_pid)):
            status = "failed"
            meta["status"] = "failed"
            meta["finished_at"] = meta.get("finished_at") or time.time()
            meta["error"] = meta.get("error") or "Job process exited unexpectedly without recording status."
            _atomic_write_json(meta_path, meta)

    now = time.time()
    started = float(meta.get("started_at") or meta.get("created_at") or now)
    end = float(meta.get("finished_at") or now)
    elapsed = round(max(0.0, end - started), 2)

    if status == "running":
        resp: dict[str, Any] = {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "elapsed_seconds": elapsed,
            "conversation_id": meta.get("conversation_id"),
            "role": meta.get("role"),
            "cwd": meta.get("cwd"),
            "runner_pid": meta.get("runner_pid"),
            "pid": meta.get("pid"),
        }
        for key in ("model", "effort", "warning", "worktree_path", "worktree_branch", "repo_root"):
            if key in meta and meta[key] is not None:
                resp[key] = meta[key]
        tail = ANSI_ESCAPE_RE.sub("", _read_tail(job_dir / "stderr.log"))
        if tail:
            resp["stderr_tail"] = tail
        return resp

    stdout_path = job_dir / "stdout.json"
    stderr_text = ANSI_ESCAPE_RE.sub("", _read_tail(job_dir / "stderr.log"))
    parsed = parse_agy_json_output(
        stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
    )

    if status == "cancelled":
        return {
            "ok": False,
            "job_id": job_id,
            "status": "cancelled",
            "elapsed_seconds": elapsed,
            "conversation_id": meta.get("conversation_id"),
            "role": meta.get("role"),
            "cwd": meta.get("cwd"),
            "stderr_tail": stderr_text,
        }

    worktree_info: dict[str, str] | None = None
    if meta.get("worktree_path"):
        worktree_info = {
            "repo_root": meta.get("repo_root", ""),
            "worktree_path": meta.get("worktree_path", ""),
            "worktree_branch": meta.get("worktree_branch", ""),
        }

    result = _build_response_payload(
        conversation_id=meta.get("conversation_id") or parsed.get("conversation_id") or "",
        role=meta.get("role") or "",
        cwd=meta.get("cwd") or "",
        returncode=int(meta.get("exit_code") if meta.get("exit_code") is not None else -1),
        parsed=parsed,
        stderr=stderr_text,
        model=meta.get("model"),
        effort=meta.get("effort"),
        worktree_info=worktree_info,
        warning=meta.get("warning"),
    )
    result["job_id"] = job_id
    result["job_status"] = status
    result["elapsed_seconds"] = elapsed
    if meta.get("error"):
        result["error"] = meta["error"]
        result["ok"] = False
    return result


def record_session(conversation_id: str, meta: dict[str, Any]) -> None:
    sessions = load_sessions()
    existing = sessions.get(conversation_id, {})
    existing.update(meta)
    sessions[conversation_id] = existing
    save_sessions(sessions)


def _build_settings_json(
    role: str,
    allow_mcp_tools: list[str] | None = None,
    allow_commands: list[str] | None = None,
) -> str | None:
    """Build per-session `--settings` JSON so headless roles don't abort on soft-denied tools."""
    if role == "autonomous" and not allow_mcp_tools and not allow_commands:
        return None
    base_allow = CODER_MCP_ALLOW if role == "coder" else READONLY_MCP_ALLOW
    allow: list[str] = list(base_allow)
    for item in allow_mcp_tools or []:
        rule = str(item).strip()
        if not rule:
            continue
        if not rule.startswith("mcp("):
            rule = f"mcp({rule})"
        if rule not in allow:
            allow.append(rule)
    for item in allow_commands or []:
        rule = str(item).strip()
        if not rule:
            continue
        if not rule.startswith("command("):
            rule = f"command({rule})"
        if rule not in allow:
            allow.append(rule)
    permissions: dict[str, list[str]] = {"allow": allow}
    if role in ("researcher", "reviewer"):
        permissions["deny"] = list(READONLY_MCP_DENY)
    settings: dict[str, Any] = {"permissions": permissions}
    if role == "coder":
        settings["toolPermission"] = "proceed-in-sandbox"
    return json.dumps(settings, separators=(",", ":"))


def build_agy_args(
    agy_bin: str,
    prompt: str,
    role: str,
    conversation_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    add_dirs: list[str] | None = None,
    allow_mcp_tools: list[str] | None = None,
    allow_commands: list[str] | None = None,
    timeout_seconds: int = 0,
) -> list[str]:
    preset = ROLE_PRESETS[role]
    model, effort, _ = _resolve_model_and_effort(model, effort)

    cmd = [agy_bin, "--output-format", "json"]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])

    cmd.extend(preset["flags"])

    settings_json = _build_settings_json(
        role, allow_mcp_tools=allow_mcp_tools, allow_commands=allow_commands
    )
    if settings_json:
        cmd.extend(["--settings", settings_json])

    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    for extra_dir in add_dirs or []:
        if extra_dir and str(extra_dir).strip():
            cmd.extend(["--add-dir", str(extra_dir).strip()])

    print_timeout = f"{timeout_seconds}s" if (timeout_seconds and timeout_seconds > 0) else "0s"
    cmd.extend(["--print-timeout", print_timeout])
    # Attach prompt with `=` so prompts starting with `-` or following flags are never misparsed.
    cmd.append(f"--print={prompt}")
    return cmd


def parse_agy_json_output(raw_stdout: str) -> dict[str, Any]:
    text = ANSI_ESCAPE_RE.sub("", raw_stdout).strip()
    if not text:
        return {"response": ""}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback if CLI emitted a non-JSON prefix line before the final JSON object.
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return {"response": text}


def parse_agy_models_output(raw_output: str) -> list[dict[str, str]]:
    cleaned = ANSI_ESCAPE_RE.sub("", raw_output)
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    for segment in cleaned.replace("\r", "\n").splitlines():
        line = segment.strip()
        if not line or line.lower().startswith("fetching available models"):
            continue
        match = MODEL_LINE_RE.match(line)
        if match:
            model_id, display_name = match.group(1), match.group(2).strip()
            if model_id not in seen:
                seen.add(model_id)
                is_orch = _is_orchestrator_model(model_id)
                models.append(
                    {
                        "id": model_id,
                        "name": display_name,
                        "is_orchestrator": is_orch,
                        "supports_effort": not is_orch,
                    }
                )
    return models


def run_agy_subprocess(
    cmd: list[str],
    cwd: str,
    timeout_seconds: int | None,
    bridge_depth: int,
) -> tuple[int, dict[str, Any], str]:
    effective_timeout = timeout_seconds if (timeout_seconds and timeout_seconds > 0) else None
    env = dict(os.environ)
    env["AGENT_BRIDGE_DEPTH"] = str(bridge_depth + 1)
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=effective_timeout,
    )
    parsed = parse_agy_json_output(proc.stdout)
    stderr = ANSI_ESCAPE_RE.sub("", proc.stderr).strip()
    return proc.returncode, parsed, stderr


def _build_response_payload(
    *,
    conversation_id: str,
    role: str,
    cwd: str,
    returncode: int,
    parsed: dict[str, Any],
    stderr: str,
    model: str | None = None,
    effort: str | None = None,
    worktree_info: dict[str, str] | None = None,
    warning: str | None = None,
) -> dict[str, Any]:
    status = parsed.get("status")
    ok = returncode == 0 and status in (None, "SUCCESS")
    payload: dict[str, Any] = {
        "ok": ok,
        "conversation_id": conversation_id,
        "role": role,
        "cwd": cwd,
        "exit_code": returncode,
        "status": status,
        "output": parsed.get("response", ""),
    }
    if model:
        payload["model"] = model
    if effort:
        payload["effort"] = effort
    if warning:
        payload["warning"] = warning
    if worktree_info:
        payload["worktree_path"] = worktree_info.get("worktree_path")
        payload["worktree_branch"] = worktree_info.get("worktree_branch")
        payload["repo_root"] = worktree_info.get("repo_root")
    for key in ("duration_seconds", "num_turns", "usage", "error"):
        if key in parsed and parsed[key] is not None:
            payload[key] = parsed[key]
    if stderr and not ok:
        payload["stderr"] = stderr
    return payload


def handle_agy_health(_args: dict[str, Any]) -> dict[str, Any]:
    agy_bin = find_agy_binary()
    if not agy_bin:
        return {"ok": False, "error": missing_agy_error()}
    try:
        res = subprocess.run(
            [agy_bin, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return {
            "ok": res.returncode == 0,
            "agy_bin": agy_bin,
            "version": (res.stdout or res.stderr).strip(),
            "roles": list(ROLE_PRESETS.keys()),
            "effort_levels": list(EFFORT_LEVELS),
        }
    except Exception as exc:
        return {"ok": False, "agy_bin": agy_bin, "error": str(exc)}


def handle_agy_list_models(_args: dict[str, Any]) -> dict[str, Any]:
    agy_bin = find_agy_binary()
    if not agy_bin:
        return {"ok": False, "error": missing_agy_error()}
    res = subprocess.run(
        [agy_bin, "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        return {
            "ok": False,
            "error": (res.stderr or res.stdout).strip() or "Failed to list `agy` models.",
        }
    models = parse_agy_models_output(res.stdout + "\n" + res.stderr)
    return {
        "ok": True,
        "effort_levels": list(EFFORT_LEVELS),
        "aliases": dict(MODEL_ALIASES),
        "models": models,
    }


def handle_agy_spawn(args: dict[str, Any]) -> dict[str, Any]:
    task = (args.get("task") or "").strip()
    cwd = (args.get("cwd") or "").strip()
    role = (args.get("role") or "reviewer").strip()
    worktree = args.get("worktree", False)
    model, effort, warning = _resolve_model_and_effort(args.get("model"), args.get("effort"))
    add_dirs = args.get("add_dirs")
    allow_mcp_tools = args.get("allow_mcp_tools")
    allow_commands = args.get("allow_commands")
    background = bool(args.get("background", False))
    timeout_seconds = int(args.get("timeout_seconds") or 0)

    if not task:
        raise ValueError("`task` must be a non-empty string.")
    if not cwd or not os.path.isdir(cwd):
        raise ValueError(f"`cwd` must be an existing directory: {cwd!r}")
    if role not in ROLE_PRESETS:
        raise ValueError(f"Unknown role {role!r}. Valid roles: {', '.join(ROLE_PRESETS)}")

    depth, depth_err = _check_bridge_depth()
    if depth_err:
        return {"ok": False, "error": depth_err}

    agy_bin = find_agy_binary()
    if not agy_bin:
        return {"ok": False, "error": missing_agy_error()}

    worktree_info: dict[str, str] | None = None
    run_cwd = cwd
    if worktree:
        worktree_info = create_git_worktree(cwd, role=role, worktree=worktree)
        run_cwd = worktree_info["worktree_path"]

    prompt = f"{ROLE_PRESETS[role]['preamble']}\n\n{task}"
    cmd = build_agy_args(
        agy_bin=agy_bin,
        prompt=prompt,
        role=role,
        model=model,
        effort=effort,
        add_dirs=add_dirs if isinstance(add_dirs, list) else None,
        allow_mcp_tools=allow_mcp_tools if isinstance(allow_mcp_tools, list) else None,
        allow_commands=allow_commands if isinstance(allow_commands, list) else None,
        timeout_seconds=timeout_seconds,
    )

    now = time.time()
    session_meta: dict[str, Any] = {
        "cwd": run_cwd,
        "role": role,
        "model": model,
        "effort": effort,
        "task_preview": task[:160],
        "created_at": now,
        "updated_at": now,
        "turns": 1,
    }
    if worktree_info:
        session_meta.update(worktree_info)

    if background:
        job_meta: dict[str, Any] = {
            "kind": "spawn",
            "cwd": run_cwd,
            "role": role,
            "model": model,
            "effort": effort,
            "warning": warning,
            "task_preview": task[:160],
        }
        if worktree_info:
            job_meta.update(worktree_info)
        return _start_detached_job(
            cmd=cmd,
            cwd=run_cwd,
            bridge_depth=depth,
            timeout_seconds=timeout_seconds,
            meta=job_meta,
            session_meta=session_meta,
        )

    returncode, parsed, stderr = run_agy_subprocess(
        cmd, cwd=run_cwd, timeout_seconds=timeout_seconds, bridge_depth=depth
    )
    conversation_id = parsed.get("conversation_id") or ""

    if conversation_id:
        session_meta["conversation_id"] = conversation_id
        record_session(conversation_id, session_meta)

    return _build_response_payload(
        conversation_id=conversation_id,
        role=role,
        cwd=run_cwd,
        returncode=returncode,
        parsed=parsed,
        stderr=stderr,
        model=model,
        effort=effort,
        worktree_info=worktree_info,
        warning=warning,
    )


def handle_agy_message(args: dict[str, Any]) -> dict[str, Any]:
    conversation_id = (args.get("conversation_id") or "").strip()
    message = (args.get("message") or "").strip()
    allow_mcp_tools = args.get("allow_mcp_tools")
    allow_commands = args.get("allow_commands")
    background = bool(args.get("background", False))
    timeout_seconds = int(args.get("timeout_seconds") or 0)

    if not conversation_id:
        raise ValueError("`conversation_id` is required.")
    if not message:
        raise ValueError("`message` must be a non-empty string.")

    depth, depth_err = _check_bridge_depth()
    if depth_err:
        return {"ok": False, "error": depth_err}

    sessions = load_sessions()
    stored = sessions.get(conversation_id, {})
    cwd = (args.get("cwd") or stored.get("cwd") or "").strip()
    role = (args.get("role") or stored.get("role") or "reviewer").strip()
    raw_model = _normalize_optional_str(args.get("model"))
    model = _resolve_model(raw_model) if raw_model is not None else _resolve_model(stored.get("model"))
    raw_effort = _normalize_optional_str(args.get("effort"))
    # Avoid leaking stored effort when switching mid-session onto an Orchestrator model.
    if raw_effort is not None:
        candidate_effort: str | None = raw_effort
    elif _is_orchestrator_model(model):
        candidate_effort = None
    else:
        candidate_effort = _normalize_optional_str(stored.get("effort"))
    model, effort, warning = _resolve_model_and_effort(model, candidate_effort)

    if not cwd or not os.path.isdir(cwd):
        raise ValueError(f"`cwd` must be an existing directory (or known from session): {cwd!r}")
    if role not in ROLE_PRESETS:
        raise ValueError(f"Unknown role {role!r}. Valid roles: {', '.join(ROLE_PRESETS)}")

    agy_bin = find_agy_binary()
    if not agy_bin:
        return {"ok": False, "error": missing_agy_error()}

    cmd = build_agy_args(
        agy_bin=agy_bin,
        prompt=message,
        role=role,
        conversation_id=conversation_id,
        model=model,
        effort=effort,
        allow_mcp_tools=allow_mcp_tools if isinstance(allow_mcp_tools, list) else None,
        allow_commands=allow_commands if isinstance(allow_commands, list) else None,
        timeout_seconds=timeout_seconds,
    )

    worktree_info: dict[str, str] | None = None
    if stored.get("worktree_path"):
        worktree_info = {
            "repo_root": stored.get("repo_root", ""),
            "worktree_path": stored.get("worktree_path", ""),
            "worktree_branch": stored.get("worktree_branch", ""),
        }

    session_meta: dict[str, Any] = {
        "conversation_id": conversation_id,
        "cwd": cwd,
        "role": role,
        "model": model,
        "effort": effort,
        "updated_at": time.time(),
        "turns": int(stored.get("turns", 1)) + 1,
    }
    if worktree_info:
        session_meta.update(worktree_info)

    if background:
        job_meta: dict[str, Any] = {
            "kind": "message",
            "conversation_id": conversation_id,
            "cwd": cwd,
            "role": role,
            "model": model,
            "effort": effort,
            "warning": warning,
            "task_preview": message[:160],
        }
        if worktree_info:
            job_meta.update(worktree_info)
        return _start_detached_job(
            cmd=cmd,
            cwd=cwd,
            bridge_depth=depth,
            timeout_seconds=timeout_seconds,
            meta=job_meta,
            session_meta=session_meta,
        )

    returncode, parsed, stderr = run_agy_subprocess(
        cmd, cwd=cwd, timeout_seconds=timeout_seconds, bridge_depth=depth
    )
    returned_cid = parsed.get("conversation_id") or conversation_id
    session_meta["conversation_id"] = returned_cid
    record_session(returned_cid, session_meta)

    return _build_response_payload(
        conversation_id=returned_cid,
        role=role,
        cwd=cwd,
        returncode=returncode,
        parsed=parsed,
        stderr=stderr,
        model=model,
        effort=effort,
        worktree_info=worktree_info,
        warning=warning,
    )


def handle_agy_status(args: dict[str, Any]) -> dict[str, Any]:
    job_id = (args.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("`job_id` is required.")
    return _read_job_status(job_id)


def handle_agy_wait(args: dict[str, Any]) -> dict[str, Any]:
    job_id = (args.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("`job_id` is required.")
    wait_seconds = int(args.get("wait_seconds", 300))
    deadline = None if wait_seconds <= 0 else (time.time() + wait_seconds)
    while True:
        info = _read_job_status(job_id)
        if info.get("job_status", info.get("status")) != "running":
            return info
        if deadline is not None and time.time() >= deadline:
            return info
        time.sleep(0.5)


def handle_agy_list_jobs(args: dict[str, Any]) -> dict[str, Any]:
    status_filter = _normalize_optional_str(args.get("status"))
    limit = int(args.get("limit", 20))
    if not JOBS_DIR.exists():
        return {"ok": True, "jobs": [], "total": 0}
    jobs: list[dict[str, Any]] = []
    for entry in JOBS_DIR.iterdir():
        if not entry.is_dir() or not (entry / "meta.json").exists():
            continue
        info = _read_job_status(entry.name)
        job_status = info.get("job_status", info.get("status"))
        if status_filter and job_status != status_filter:
            continue
        summary = {
            "job_id": info.get("job_id"),
            "status": job_status,
            "conversation_id": info.get("conversation_id"),
            "role": info.get("role"),
            "model": info.get("model"),
            "effort": info.get("effort"),
            "cwd": info.get("cwd"),
            "elapsed_seconds": info.get("elapsed_seconds"),
            "exit_code": info.get("exit_code"),
        }
        summary = {k: v for k, v in summary.items() if v is not None}
        try:
            meta = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
            summary["created_at"] = meta.get("created_at")
            if meta.get("task_preview"):
                summary["task_preview"] = meta.get("task_preview")
        except Exception:
            pass
        jobs.append(summary)
    jobs.sort(key=lambda j: j.get("created_at") or 0, reverse=True)
    return {"ok": True, "jobs": jobs[:limit], "total": len(jobs)}


def handle_agy_cancel(args: dict[str, Any]) -> dict[str, Any]:
    job_id = (args.get("job_id") or "").strip()
    force = bool(args.get("force", False))
    if not job_id:
        raise ValueError("`job_id` is required.")
    meta_path = JOBS_DIR / job_id / "meta.json"
    if not meta_path.exists():
        return {"ok": False, "error": f"Unknown job_id: {job_id!r}"}

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("status") != "running":
        return {"ok": True, "job_id": job_id, "status": meta.get("status"), "already_finished": True}

    sig = signal.SIGKILL if force else signal.SIGTERM
    runner_pid = meta.get("runner_pid")
    child_pid = meta.get("pid")
    meta["status"] = "cancelled"
    meta["finished_at"] = time.time()
    _atomic_write_json(meta_path, meta)

    killed = False
    if runner_pid and _is_pid_alive(runner_pid):
        try:
            os.killpg(runner_pid, sig)
            killed = True
        except ProcessLookupError:
            pass
    if not killed and child_pid and _is_pid_alive(child_pid):
        try:
            os.kill(child_pid, sig)
            killed = True
        except ProcessLookupError:
            pass
    return {"ok": True, "job_id": job_id, "status": "cancelled", "signal": sig.name, "killed": killed}


def handle_agy_remove_worktree(args: dict[str, Any]) -> dict[str, Any]:
    conversation_id = (args.get("conversation_id") or "").strip()
    delete_branch = bool(args.get("delete_branch", False))
    force = bool(args.get("force", False))

    if not conversation_id:
        raise ValueError("`conversation_id` is required.")

    sessions = load_sessions()
    stored = sessions.get(conversation_id)
    if not stored or not stored.get("worktree_path") or not stored.get("repo_root"):
        return {
            "ok": False,
            "error": f"No managed git worktree recorded for conversation_id {conversation_id!r}.",
        }

    repo_root = stored["repo_root"]
    worktree_path = stored["worktree_path"]
    worktree_branch = stored.get("worktree_branch")

    rm_cmd = ["git", "-C", repo_root, "worktree", "remove"]
    if force:
        rm_cmd.append("--force")
    rm_cmd.append(worktree_path)

    rm_res = subprocess.run(rm_cmd, capture_output=True, text=True, timeout=30)
    if rm_res.returncode != 0:
        return {
            "ok": False,
            "worktree_path": worktree_path,
            "error": (rm_res.stderr or rm_res.stdout).strip(),
        }

    branch_deleted = False
    branch_error: str | None = None
    if delete_branch and worktree_branch:
        br_cmd = ["git", "-C", repo_root, "branch", "-D" if force else "-d", worktree_branch]
        br_res = subprocess.run(br_cmd, capture_output=True, text=True, timeout=15)
        if br_res.returncode == 0:
            branch_deleted = True
        else:
            branch_error = (br_res.stderr or br_res.stdout).strip()

    record_session(
        conversation_id,
        {"worktree_removed_at": time.time(), "updated_at": time.time()},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "conversation_id": conversation_id,
        "removed_worktree_path": worktree_path,
        "worktree_branch": worktree_branch,
        "branch_deleted": branch_deleted,
    }
    if branch_error:
        payload["branch_error"] = branch_error
    return payload


def handle_agy_list_sessions(args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 20))
    sessions = list(load_sessions().values())
    sessions.sort(key=lambda s: s.get("updated_at", s.get("created_at", 0)), reverse=True)
    return {"sessions": sessions[:limit], "total": len(sessions)}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "agy_spawn",
        "description": (
            "Spawn a new Google Antigravity (`agy -p`) subagent session with a role preset "
            "('researcher', 'reviewer', 'coder', 'autonomous'), optional prompt-driven `model`/`effort`, "
            "and automatic git worktree isolation (`worktree: true` or a branch slug). "
            "Returns a `conversation_id` you can pass to `agy_message` for multi-turn follow-ups."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Clear assignment, context, and expected output for the Antigravity subagent.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the repository or working directory.",
                },
                "role": {
                    "type": "string",
                    "enum": list(ROLE_PRESETS.keys()),
                    "default": "reviewer",
                    "description": (
                        "Permission & persona preset: researcher (`--mode plan --sandbox`), "
                        "reviewer (`--mode plan --sandbox` adversarial critique), "
                        "coder (`--mode accept-edits`), autonomous (`--dangerously-skip-permissions`)."
                    ),
                },
                "worktree": {
                    "type": ["boolean", "string"],
                    "default": False,
                    "description": (
                        "Pass true (or a slug string) to automatically create an isolated git worktree under "
                        "`.agy-worktrees/<slug>` on branch `agy/<slug>`. Recommended for parallel `coder`/`autonomous` runs."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Optional `agy` model ID or alias (call `agy_list_models` to inspect available models). "
                        "Supports Orchestrator aliases: 'orchestrator' / 'orchestrator-neon' -> "
                        "'gemini-pro-orchestrator-neon', 'orchestrator-carbon' -> 'gemini-pro-orchestrator'. "
                        "Match what the user prompt specifies; leave omitted if unspecified."
                    ),
                },
                "effort": {
                    "type": "string",
                    "enum": list(EFFORT_LEVELS),
                    "description": (
                        "Optional reasoning effort (`--effort`: none, low, medium, high, xhigh, max). "
                        "Match what the user prompt specifies; omitted automatically for Orchestrator models "
                        "(which manage planning/execution internally and reject `--effort`)."
                    ),
                },
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional additional directories to expose via `--add-dir`.",
                },
                "allow_mcp_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional extra MCP permission rules (e.g. 'server/tool' or 'server/*') added to per-session "
                        "`--settings`. Read-only `agy-fast_fast` tools are pre-allowed for all roles; `apply_edits` and "
                        "`run_checks` are also pre-allowed for `coder`."
                    ),
                },
                "allow_commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional shell command permission rules (e.g. 'git', 'python3', 'go test') added as "
                        "`command(...)` rules in per-session `--settings`. `coder` already runs with `proceed-in-sandbox`."
                    ),
                },
                "background": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Run detached in the background and return `job_id` immediately. Survives MCP restarts; "
                        "check/wait/cancel with `agy_status`, `agy_wait`, `agy_list_jobs`, `agy_cancel`."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "default": 0,
                    "description": "Optional timeout in seconds (0 = wait until completion). Leave omitted unless the user explicitly asks for a cap.",
                },
            },
            "required": ["task", "cwd"],
        },
    },
    {
        "name": "agy_message",
        "description": (
            "Send a follow-up message to an existing Antigravity subagent session (`--conversation <id>`), "
            "preserving its conversation context, working directory/worktree, role, model, and effort."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID returned by `agy_spawn`.",
                },
                "message": {
                    "type": "string",
                    "description": "Follow-up task, critique, or question.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory (optional if recorded from `agy_spawn`).",
                },
                "role": {
                    "type": "string",
                    "enum": list(ROLE_PRESETS.keys()),
                    "description": "Optional role override (defaults to the session's original role).",
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Optional model ID or alias override (supports 'orchestrator', 'orchestrator-neon', "
                        "'orchestrator-carbon'; defaults to the session's stored model)."
                    ),
                },
                "effort": {
                    "type": "string",
                    "enum": list(EFFORT_LEVELS),
                    "description": (
                        "Optional effort override (none, low, medium, high, xhigh, max; defaults to stored effort, "
                        "or omitted automatically when switching to an Orchestrator model)."
                    ),
                },
                "allow_mcp_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra MCP permission rules (e.g. 'server/tool' or 'server/*') added to per-session `--settings`.",
                },
                "allow_commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional shell command permission rules (e.g. 'git', 'python3') added as `command(...)` rules in per-session `--settings`.",
                },
                "background": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Run detached in the background and return `job_id` immediately. Survives MCP restarts; "
                        "check/wait/cancel with `agy_status`, `agy_wait`, `agy_list_jobs`, `agy_cancel`."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "default": 0,
                    "description": "Optional timeout in seconds (0 = wait until completion). Leave omitted unless the user explicitly asks for a cap.",
                },
            },
            "required": ["conversation_id", "message"],
        },
    },
    {
        "name": "agy_status",
        "description": "Check status of a background job started with `background=true` (returns final output when finished, or `stderr_tail` while running).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by `agy_spawn` or `agy_message`."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "agy_wait",
        "description": "Wait up to `wait_seconds` for a background job to finish (0 = wait until done), returning its status/output immediately upon completion.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by `agy_spawn` or `agy_message`."},
                "wait_seconds": {
                    "type": "integer",
                    "default": 300,
                    "description": "Maximum seconds to wait before returning current status (0 = wait until completion).",
                },
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "agy_list_jobs",
        "description": "List recent background Antigravity jobs, optionally filtered by status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(JOB_STATUS_VALUES), "description": "Optional status filter."},
                "limit": {"type": "integer", "default": 20, "description": "Maximum number of jobs to return."},
            },
        },
    },
    {
        "name": "agy_cancel",
        "description": "Cancel a running background Antigravity job (sends SIGTERM to its process group, or SIGKILL if `force=true`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID to cancel."},
                "force": {"type": "boolean", "default": False, "description": "Use SIGKILL instead of SIGTERM."},
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "agy_list_models",
        "description": "List available Antigravity (`agy models`) model IDs, display names, and supported effort levels.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "agy_list_sessions",
        "description": "List recent Antigravity subagent sessions spawned through this MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum number of recent sessions to return.",
                }
            },
        },
    },
    {
        "name": "agy_remove_worktree",
        "description": "Remove a git worktree previously created by `agy_spawn(worktree=...)`, optionally deleting its `agy/<slug>` branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Conversation ID whose managed worktree should be removed.",
                },
                "delete_branch": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also delete the `agy/<slug>` branch (`-d`, or `-D` if `force=true`).",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Force removal even with uncommitted changes or unmerged branch.",
                },
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "agy_health",
        "description": "Verify that the `agy` CLI binary is installed, executable, and report its version.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

TOOL_HANDLERS = {
    "agy_spawn": handle_agy_spawn,
    "agy_message": handle_agy_message,
    "agy_status": handle_agy_status,
    "agy_wait": handle_agy_wait,
    "agy_list_jobs": handle_agy_list_jobs,
    "agy_cancel": handle_agy_cancel,
    "agy_list_models": handle_agy_list_models,
    "agy_list_sessions": handle_agy_list_sessions,
    "agy_remove_worktree": handle_agy_remove_worktree,
    "agy_health": handle_agy_health,
}


def process_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request/notification. Returns None for notifications."""
    msg_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if msg_id is None:
        return None

    try:
        if method == "initialize":
            client_version = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            result = {
                "protocolVersion": client_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            handler = TOOL_HANDLERS.get(tool_name)
            if handler is None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            try:
                data = handler(tool_args)
                is_error = isinstance(data, dict) and data.get("ok") is False
                result = {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "isError": is_error,
                }
            except subprocess.TimeoutExpired as exc:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"ok": False, "error": f"Antigravity timed out after {exc.timeout}s"},
                                indent=2,
                            ),
                        }
                    ],
                    "isError": True,
                }
            except Exception as exc:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"ok": False, "error": str(exc)}, indent=2),
                        }
                    ],
                    "isError": True,
                }
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32603, "message": str(exc)},
        }


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--run-job":
        run_detached_job(Path(sys.argv[2]))
        return
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        resp = process_request(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
