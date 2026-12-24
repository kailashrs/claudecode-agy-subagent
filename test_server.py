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
        self.orig_sessions_path = server.SESSIONS_PATH
        server.SESSIONS_PATH = self.sessions_file

    def tearDown(self) -> None:
        server.SESSIONS_PATH = self.orig_sessions_path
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
        )
        self.assertIn("xhigh", xhigh_cmd)
        coder_settings = json.loads(xhigh_cmd[xhigh_cmd.index("--settings") + 1])
        self.assertIn("mcp(ghidra/*)", coder_settings["permissions"]["allow"])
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
            "claude-opus-5-5-high      Claude Opus 5.5 (High)\n"
            "gemini-4-neon-high        Gemini Neon (High)\n"
        )
        models = server.parse_agy_models_output(raw)
        self.assertEqual(
            models,
            [
                {"id": "gemini-4-neon-high", "name": "Gemini Neon (High)"},
                {"id": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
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


if __name__ == "__main__":
    unittest.main()
