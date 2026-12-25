#!/usr/bin/env python3
"""Unit tests for the agy-subagent MCP server."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server


class AgySubagentServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.sessions_file = Path(self.tmpdir.name) / ".sessions.json"
        self.jobs_dir = Path(self.tmpdir.name) / ".jobs"
        self.orig_sessions_path = server.SESSIONS_PATH
        self.orig_jobs_dir = server.JOBS_DIR
        server.SESSIONS_PATH = self.sessions_file
        server.JOBS_DIR = self.jobs_dir

    def tearDown(self) -> None:
        server.SESSIONS_PATH = self.orig_sessions_path
        server.JOBS_DIR = self.orig_jobs_dir
        self.tmpdir.cleanup()

    def _init_temp_git_repo(self) -> Path:
        repo = Path(self.tmpdir.name) / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True
        )
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        return repo

    def test_mcp_initialize_and_tools_list(self) -> None:
        init_resp = server.process_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        self.assertIsNotNone(init_resp)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agy-subagent")
        self.assertIsNone(server.process_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        list_resp = server.process_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "agy_spawn",
                "agy_message",
                "agy_status",
                "agy_wait",
                "agy_list_jobs",
                "agy_cancel",
                "agy_list_models",
                "agy_list_sessions",
                "agy_remove_worktree",
                "agy_health",
            ],
        )

    def test_role_presets_and_print_flag_safety(self) -> None:
        reviewer_cmd = server.build_agy_args(
            agy_bin="/opt/homebrew/bin/agy",
            prompt="- check leading dash",
            role="reviewer",
            model="gemini-4-neon-high",
            effort="high",
            add_dirs=["/tmp/extra"],
        )
        self.assertIn("--mode", reviewer_cmd)
        self.assertIn("plan", reviewer_cmd)
        self.assertIn("--sandbox", reviewer_cmd)
        self.assertIn("--model", reviewer_cmd)
        self.assertIn("gemini-4-neon-high", reviewer_cmd)
        self.assertIn("--effort", reviewer_cmd)
        self.assertIn("high", reviewer_cmd)
        self.assertIn("--add-dir", reviewer_cmd)
        self.assertIn("--settings", reviewer_cmd)
        settings_payload = json.loads(reviewer_cmd[reviewer_cmd.index("--settings") + 1])
        self.assertIn("mcp(agy-fast_fast/batch_search)", settings_payload["permissions"]["allow"])
        self.assertIn("mcp(agy-fast_fast/apply_edits)", settings_payload["permissions"]["deny"])
        self.assertIn("0s", reviewer_cmd)
        self.assertEqual(reviewer_cmd[-1], "--print=- check leading dash")

        xhigh_cmd = server.build_agy_args(
            agy_bin="/opt/homebrew/bin/agy",
            prompt="deep review",
            role="coder",
            effort="xhigh",
            allow_mcp_tools=["ghidra/*"],
            allow_commands=["go test"],
        )
        self.assertIn("xhigh", xhigh_cmd)
        self.assertIn("--sandbox", xhigh_cmd)
        coder_settings = json.loads(xhigh_cmd[xhigh_cmd.index("--settings") + 1])
        self.assertEqual(coder_settings["toolPermission"], "proceed-in-sandbox")
        self.assertIn("mcp(agy-fast_fast/apply_edits)", coder_settings["permissions"]["allow"])
        self.assertIn("mcp(agy-fast_fast/run_checks)", coder_settings["permissions"]["allow"])
        self.assertIn("mcp(ghidra/*)", coder_settings["permissions"]["allow"])
        self.assertIn("command(go test)", coder_settings["permissions"]["allow"])
        self.assertNotIn("deny", coder_settings["permissions"])

        auto_cmd = server.build_agy_args(
            agy_bin="/opt/homebrew/bin/agy",
            prompt="build it",
            role="autonomous",
            conversation_id="cid-1",
            timeout_seconds=120,
        )
        self.assertIn("--conversation", auto_cmd)
        self.assertIn("cid-1", auto_cmd)
        self.assertIn("--dangerously-skip-permissions", auto_cmd)
        self.assertIn("120s", auto_cmd)

        with self.assertRaises(ValueError):
            server.build_agy_args(
                agy_bin="/opt/homebrew/bin/agy",
                prompt="x",
                role="reviewer",
                effort="ultra",
            )

    def test_parse_agy_models_output_strips_ansi_and_spinner(self) -> None:
        raw = (
            "\r\x1b[2K⠋ Fetching available models...\r\n"
            "gemini-4-neon-high\tGemini Neon (High)\n"
            "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
            "claude-opus-5-5-high      Claude Opus 5.5 (High)\n"
            "gemini-4-neon-high        Gemini Neon (High)\n"
        )
        models = server.parse_agy_models_output(raw)
        self.assertEqual(
            models,
            [
                {
                    "id": "gemini-4-neon-high",
                    "name": "Gemini Neon (High)",
                    "is_orchestrator": False,
                    "supports_effort": True,
                },
                {
                    "id": "gemini-pro-orchestrator-neon",
                    "name": "Orchestrator (Neon)",
                    "is_orchestrator": True,
                    "supports_effort": False,
                },
                {
                    "id": "claude-opus-5-5-high",
                    "name": "Claude Opus 5.5 (High)",
                    "is_orchestrator": False,
                    "supports_effort": True,
                },
            ],
        )

    def test_spawn_resume_and_worktree_cleanup(self) -> None:
        repo = self._init_temp_git_repo()
        fake_spawn_out = json.dumps(
            {
                "conversation_id": "conv-abc",
                "status": "SUCCESS",
                "response": "Implemented feature",
                "duration_seconds": 4.2,
                "num_turns": 2,
                "usage": {"total_tokens": 500},
            }
        )
        fake_msg_out = json.dumps(
            {
                "conversation_id": "conv-abc",
                "status": "SUCCESS",
                "response": "Fixed edge case",
                "duration_seconds": 2.1,
                "num_turns": 1,
            }
        )

        with mock.patch.object(server, "find_agy_binary", return_value="/opt/homebrew/bin/agy"):
            with mock.patch.dict(os.environ, {"AGENT_BRIDGE_DEPTH": "0"}, clear=False):
                real_run = subprocess.run

                def fake_run(cmd, *args, **kwargs):
                    if cmd[0] == "git":
                        return real_run(cmd, *args, **kwargs)
                    if "--conversation" in cmd:
                        self.assertEqual(kwargs["env"]["AGENT_BRIDGE_DEPTH"], "1")
                        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=fake_msg_out, stderr="")
                    self.assertEqual(kwargs["env"]["AGENT_BRIDGE_DEPTH"], "1")
                    self.assertIsNone(kwargs["timeout"])
                    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=fake_spawn_out, stderr="")

                with mock.patch("subprocess.run", side_effect=fake_run):
                    spawn_resp = server.process_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "tools/call",
                            "params": {
                                "name": "agy_spawn",
                                "arguments": {
                                    "task": "Add helper",
                                    "cwd": str(repo),
                                    "role": "coder",
                                    "worktree": "my feature!",
                                    "model": "gemini-helium-high",
                                    "effort": "high",
                                },
                            },
                        }
                    )
                    spawn_data = json.loads(spawn_resp["result"]["content"][0]["text"])
                    self.assertTrue(spawn_data["ok"])
                    self.assertEqual(spawn_data["conversation_id"], "conv-abc")
                    self.assertEqual(spawn_data["worktree_branch"], "agy/my-feature")
                    self.assertTrue(Path(spawn_data["worktree_path"]).is_dir())

                    msg_resp = server.process_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 11,
                            "method": "tools/call",
                            "params": {
                                "name": "agy_message",
                                "arguments": {"conversation_id": "conv-abc", "message": "Handle empty input"},
                            },
                        }
                    )
                    msg_data = json.loads(msg_resp["result"]["content"][0]["text"])
                    self.assertTrue(msg_data["ok"])
                    self.assertEqual(msg_data["model"], "gemini-helium-high")
                    self.assertEqual(msg_data["effort"], "high")
                    self.assertEqual(msg_data["worktree_path"], spawn_data["worktree_path"])

                rm_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "agy_remove_worktree",
                            "arguments": {
                                "conversation_id": "conv-abc",
                                "delete_branch": True,
                                "force": True,
                            },
                        },
                    }
                )
                rm_data = json.loads(rm_resp["result"]["content"][0]["text"])
                self.assertTrue(rm_data["ok"])
                self.assertTrue(rm_data["branch_deleted"])
                self.assertFalse(Path(spawn_data["worktree_path"]).exists())

    def test_orchestrator_aliases_and_effort_stripping(self) -> None:
        cmd = server.build_agy_args(
            agy_bin="/opt/homebrew/bin/agy",
            prompt="plan refactor",
            role="reviewer",
            model="orchestrator-carbon",
            effort="high",
        )
        self.assertIn("--model", cmd)
        self.assertIn("gemini-pro-orchestrator", cmd)
        self.assertNotIn("--effort", cmd)

        fake_out = json.dumps(
            {
                "conversation_id": "conv-orch",
                "status": "SUCCESS",
                "response": "Done",
                "duration_seconds": 1.0,
                "num_turns": 1,
            }
        )
        with mock.patch.object(server, "find_agy_binary", return_value="/opt/homebrew/bin/agy"):
            with mock.patch.dict(os.environ, {"AGENT_BRIDGE_DEPTH": "0"}, clear=False):
                with mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_out, stderr=""),
                ) as mock_run:
                    # Explicit effort with Orchestrator alias warns & omits --effort
                    spawn_resp = server.process_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 40,
                            "method": "tools/call",
                            "params": {
                                "name": "agy_spawn",
                                "arguments": {
                                    "task": "Audit architecture",
                                    "cwd": self.tmpdir.name,
                                    "role": "reviewer",
                                    "model": "orchestrator",
                                    "effort": "high",
                                },
                            },
                        }
                    )
                    data = json.loads(spawn_resp["result"]["content"][0]["text"])
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["model"], "gemini-pro-orchestrator-neon")
                    self.assertNotIn("effort", data)
                    self.assertIn("does not support --effort", data["warning"])
                    self.assertNotIn("--effort", mock_run.call_args_list[0].args[0])

                    # Switching a non-orchestrator session with stored effort -> orchestrator clears effort silently
                    server.record_session(
                        "conv-switch",
                        {
                            "conversation_id": "conv-switch",
                            "cwd": self.tmpdir.name,
                            "role": "coder",
                            "model": "gemini-4-neon-high",
                            "effort": "high",
                            "turns": 1,
                        },
                    )
                    msg_resp = server.process_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 41,
                            "method": "tools/call",
                            "params": {
                                "name": "agy_message",
                                "arguments": {
                                    "conversation_id": "conv-switch",
                                    "message": "Continue with orchestrator",
                                    "model": "orchestrator-carbon",
                                },
                            },
                        }
                    )
                    msg_data = json.loads(msg_resp["result"]["content"][0]["text"])
                    self.assertTrue(msg_data["ok"])
                    self.assertEqual(msg_data["model"], "gemini-pro-orchestrator")
                    self.assertNotIn("effort", msg_data)
                    self.assertNotIn("warning", msg_data)
                    self.assertNotIn("--effort", mock_run.call_args_list[1].args[0])

    def test_recursion_guard_blocks_nested_bridge(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_BRIDGE_DEPTH": "1", "AGENT_BRIDGE_MAX_DEPTH": "1"}):
            resp = server.process_request(
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {
                        "name": "agy_spawn",
                        "arguments": {"task": "loop", "cwd": self.tmpdir.name, "role": "reviewer"},
                    },
                }
            )
            self.assertTrue(resp["result"]["isError"])
            data = json.loads(resp["result"]["content"][0]["text"])
            self.assertIn("recursion limit", data["error"])

    def test_missing_agy_binary_returns_actionable_error(self) -> None:
        with mock.patch.object(server, "find_agy_binary", return_value=None):
            resp = server.process_request(
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {"name": "agy_health", "arguments": {}},
                }
            )
            self.assertTrue(resp["result"]["isError"])
            data = json.loads(resp["result"]["content"][0]["text"])
            self.assertIn("AGY_BIN", data["error"])

    def test_background_job_wait_list_and_cancel(self) -> None:
        fake_cli = Path(self.tmpdir.name) / "fake_agy.py"
        fake_cli.write_text(
            "import json, os, sys, time\n"
            "args = ' '.join(sys.argv[1:])\n"
            "if 'SLEEP_FOREVER' in args:\n"
            "    time.sleep(30)\n"
            "assert os.environ.get('AGENT_BRIDGE_DEPTH') == '1'\n"
            "print(json.dumps({'conversation_id': 'bg-conv-1', 'status': 'SUCCESS', 'response': 'AGY_BG_DONE', 'num_turns': 1}))\n",
            encoding="utf-8",
        )
        wrapper = Path(self.tmpdir.name) / "fake_agy.sh"
        wrapper.write_text(f"#!/bin/sh\nexec python3 {fake_cli} \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)

        with mock.patch.object(server, "find_agy_binary", return_value=str(wrapper)):
            with mock.patch.dict(os.environ, {"AGENT_BRIDGE_DEPTH": "0"}, clear=False):
                spawn_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 60,
                        "method": "tools/call",
                        "params": {
                            "name": "agy_spawn",
                            "arguments": {
                                "task": "quick bg task",
                                "cwd": self.tmpdir.name,
                                "role": "researcher",
                                "background": True,
                            },
                        },
                    }
                )
                spawn_data = json.loads(spawn_resp["result"]["content"][0]["text"])
                self.assertTrue(spawn_data["ok"])
                self.assertEqual(spawn_data["status"], "running")
                job_id = spawn_data["job_id"]

                wait_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 61,
                        "method": "tools/call",
                        "params": {"name": "agy_wait", "arguments": {"job_id": job_id, "wait_seconds": 15}},
                    }
                )
                wait_data = json.loads(wait_resp["result"]["content"][0]["text"])
                self.assertTrue(wait_data["ok"])
                self.assertEqual(wait_data["job_status"], "completed")
                self.assertEqual(wait_data["conversation_id"], "bg-conv-1")
                self.assertEqual(wait_data["output"], "AGY_BG_DONE")
                self.assertIn("bg-conv-1", server.load_sessions())

                list_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 62,
                        "method": "tools/call",
                        "params": {"name": "agy_list_jobs", "arguments": {"status": "completed"}},
                    }
                )
                list_data = json.loads(list_resp["result"]["content"][0]["text"])
                self.assertEqual(list_data["total"], 1)

                slow_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 63,
                        "method": "tools/call",
                        "params": {
                            "name": "agy_spawn",
                            "arguments": {
                                "task": "SLEEP_FOREVER",
                                "cwd": self.tmpdir.name,
                                "role": "researcher",
                                "background": True,
                            },
                        },
                    }
                )
                slow_job_id = json.loads(slow_resp["result"]["content"][0]["text"])["job_id"]
                cancel_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 64,
                        "method": "tools/call",
                        "params": {"name": "agy_cancel", "arguments": {"job_id": slow_job_id}},
                    }
                )
                cancel_data = json.loads(cancel_resp["result"]["content"][0]["text"])
                self.assertTrue(cancel_data["ok"])
                self.assertEqual(cancel_data["status"], "cancelled")
                self.assertEqual(server._read_job_status(slow_job_id)["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
