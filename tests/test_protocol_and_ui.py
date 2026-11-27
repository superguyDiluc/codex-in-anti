#!/usr/bin/env python3
"""Unit and integration tests for codex-in-anti communication protocol, watchdog, probe, and UI rules."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER_PATH = REPO_ROOT / "plugin" / "codex-in-anti" / "server" / "mcp_server.py"
CODEX_RUN_PATH = REPO_ROOT / "skill" / "codex-worker" / "scripts" / "codex_run.py"
APP_HTML_PATH = REPO_ROOT / "plugin" / "codex-in-anti" / "assets" / "app.html"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mcp_mod = load_module("mcp_server_under_test", MCP_SERVER_PATH)
run_mod = load_module("codex_run_under_test", CODEX_RUN_PATH)


class CodexWorkerProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)
        self.data_dir = self.root / "plugin_data"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.fake_codex = self.root / "fake_codex.py"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _write_fake_codex(self, script_body: str) -> Path:
        self.fake_codex.write_text(
            "#!/usr/bin/env python3\n" + textwrap.dedent(script_body),
            encoding="utf-8",
        )
        self.fake_codex.chmod(0o755)
        return self.fake_codex

    def test_running_poll_returns_non_error_compact_pulse_and_closes_loop(self) -> None:
        """验证后台运行中轮询返回 isError=False 与紧凑脉搏，且持续活跃任务完整走完闭环。"""
        fake_bin = self._write_fake_codex(
            """
            import json, sys, time
            out_idx = sys.argv.index("-o") + 1
            out_file = sys.argv[out_idx]

            def emit(obj):
                sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
                sys.stdout.flush()

            emit({"type": "thread.started", "thread_id": "sid-test-001"})
            emit({
                "type": "item.started",
                "item": {"id": "cmd_1", "type": "command_execution", "command": "pytest -q", "status": "in_progress", "exit_code": None}
            })
            emit({
                "type": "item.completed",
                "item": {"id": "fc_1", "type": "file_change", "status": "completed", "changes": [{"path": "backend/app/service.py", "kind": "modify"}]}
            })
            emit({
                "type": "item.completed",
                "item": {"id": "msg_1", "type": "agent_message", "text": "Running unit tests before closing handoff."}
            })
            time.sleep(2.2)
            emit({
                "type": "item.completed",
                "item": {"id": "cmd_1", "type": "command_execution", "command": "pytest -q", "status": "completed", "exit_code": 0, "aggregated_output": "4 passed"}
            })
            emit({"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 150, "reasoning_output_tokens": 40}})
            handoff = {
                "status": "done",
                "summary": "Implemented service and verified tests.",
                "changed_files": ["backend/app/service.py"],
                "verification": [{"command": "pytest -q", "passed": True, "notes": "4 passed"}],
                "risks": [],
                "next_steps": []
            }
            with open(out_file, "w", encoding="utf-8") as fh:
                json.dump(handoff, fh)
            """
        )

        orig_find = mcp_mod.codex_run.find_codex_bin
        mcp_mod.codex_run.find_codex_bin = lambda: str(fake_bin)
        try:
            manager = mcp_mod.RunManager(self.data_dir)
            server = mcp_mod.McpServer(manager)

            start_resp = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "start_codex_task",
                        "arguments": {
                            "prompt": "Implement service and run pytest",
                            "cwd": str(self.workspace),
                        },
                    },
                }
            )
            assert start_resp is not None
            run_id = start_resp["result"]["structuredContent"]["run_id"]
            self.assertTrue(start_resp["result"]["structuredContent"]["persist"])
            self.assertFalse(start_resp["result"]["isError"])

            time.sleep(0.35)

            # 1. 在途轮询（切片 1s）：必须返回 isError=False 与紧凑 [CODEX_IN_PROGRESS] 文本
            wait_running = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "wait_codex_task",
                        "arguments": {"run_id": run_id, "timeout": 1},
                    },
                }
            )
            assert wait_running is not None
            w_res = wait_running["result"]
            self.assertFalse(w_res["isError"])
            pulse_text = w_res["content"][0]["text"]
            self.assertIn("[CODEX_IN_PROGRESS]", pulse_text)
            self.assertIn("backend/app/service.py", pulse_text)
            self.assertNotIn('"output_file":', pulse_text)
            self.assertLess(len(pulse_text.splitlines()), 8)

            # 2. 探针巡检修改范围与漂移：验证合规范围与越界范围都能精准识别
            probe_ok = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "probe_codex_task",
                        "arguments": {
                            "run_id": run_id,
                            "allowed_paths": ["backend/app"],
                        },
                    },
                }
            )
            assert probe_ok is not None
            self.assertFalse(probe_ok["result"]["structuredContent"]["drift_detected"])

            probe_drift = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "probe_codex_task",
                        "arguments": {
                            "run_id": run_id,
                            "allowed_paths": ["docs/only"],
                        },
                    },
                }
            )
            assert probe_drift is not None
            drift_sc = probe_drift["result"]["structuredContent"]
            self.assertTrue(drift_sc["drift_detected"])
            self.assertEqual(drift_sc["out_of_scope_files"], ["backend/app/service.py"])

            # 3. 再次等待（故意传入超大 timeout=600 验证钳制不报错）直至任务完整闭环
            wait_done = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "wait_codex_task",
                        "arguments": {"run_id": run_id, "timeout": 600},
                    },
                }
            )
            assert wait_done is not None
            done_res = wait_done["result"]
            self.assertFalse(done_res["isError"])
            done_sc = done_res["structuredContent"]
            self.assertEqual(done_sc["status"], "done")
            self.assertTrue(done_sc["ok"])
            self.assertEqual(done_sc["protocol_state"], "completed_ok")
            self.assertEqual(done_sc["result"]["status"], "done")
        finally:
            mcp_mod.codex_run.find_codex_bin = orig_find

    def test_stop_codex_task_and_missing_session_guard(self) -> None:
        """验证发现漂移后 stop_codex_task 可优雅停止，且恢复不存在的 session_id 会提前拦截。"""
        fake_bin = self._write_fake_codex(
            """
            import json, sys, time
            sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "sid-loop"}) + "\\n")
            sys.stdout.flush()
            time.sleep(30)
            """
        )
        orig_find = mcp_mod.codex_run.find_codex_bin
        mcp_mod.codex_run.find_codex_bin = lambda: str(fake_bin)
        try:
            manager = mcp_mod.RunManager(self.data_dir)
            server = mcp_mod.McpServer(manager)

            # 恢复不存在的 session_id 应直接返回清晰错误
            bad_resume = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "start_codex_task",
                        "arguments": {
                            "prompt": "Continue work",
                            "cwd": str(self.workspace),
                            "session_id": "nonexistent-session-999999",
                        },
                    },
                }
            )
            assert bad_resume is not None
            self.assertIn("error", bad_resume)
            self.assertIn("rollout file not found", bad_resume["error"]["message"])

            # 启动长任务并主动调用 stop_codex_task 中止
            started = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "start_codex_task",
                        "arguments": {"prompt": "Long task", "cwd": str(self.workspace)},
                    },
                }
            )
            assert started is not None
            rid = started["result"]["structuredContent"]["run_id"]
            time.sleep(0.2)

            stopped = server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "stop_codex_task",
                        "arguments": {"run_id": rid, "reason": "Scope drift outside module"},
                    },
                }
            )
            assert stopped is not None
            self.assertFalse(stopped["result"]["isError"])
            self.assertEqual(stopped["result"]["structuredContent"]["status"], "cancelled")
            self.assertIn("Scope drift outside module", stopped["result"]["structuredContent"]["error"])

            # 等待后台工作线程完成收尾刷盘后再清理临时目录
            server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {
                        "name": "wait_codex_task",
                        "arguments": {"run_id": rid, "timeout": 5},
                    },
                }
            )
        finally:
            mcp_mod.codex_run.find_codex_bin = orig_find

    def test_activity_watchdog_keeps_active_process_alive_and_catches_deadlock(self) -> None:
        """验证活跃输出持续续期看门狗，而零输出死锁能被 idle_timeout 准确捕获。"""
        # 1. 每 0.4s 输出一次事件，共持续 1.6s，idle_timeout=1s -> 应顺利完成而不超时
        active_bin = self._write_fake_codex(
            """
            import json, sys, time
            out_file = sys.argv[sys.argv.index("-o") + 1]
            for i in range(4):
                sys.stdout.write(json.dumps({"type": "item.completed", "item": {"id": f"m{i}", "type": "reasoning", "text": "step"}}) + "\\n")
                sys.stdout.flush()
                time.sleep(0.35)
            with open(out_file, "w", encoding="utf-8") as f:
                json.dump({"status": "done", "summary": "ok", "changed_files": []}, f)
            """
        )
        log_f = self.root / "active.log"
        out_f = self.root / "active_out.json"
        res_active = run_mod.run_codex(
            [str(active_bin), "-o", str(out_f)],
            log_f,
            out_f,
            timeout=0,
            idle_timeout=1,
            quiet=True,
        )
        self.assertTrue(res_active["ok"])
        self.assertFalse(res_active["timed_out"])

        # 2. 完全无输出睡眠 10s，idle_timeout=1s -> 应在 ~2s 内被判定为死锁终止
        stalled_bin = self._write_fake_codex(
            """
            import time
            time.sleep(10)
            """
        )
        res_stalled = run_mod.run_codex(
            [str(stalled_bin), "-o", str(self.root / "stalled_out.json")],
            self.root / "stalled.log",
            self.root / "stalled_out.json",
            timeout=0,
            idle_timeout=1,
            quiet=True,
        )
        self.assertFalse(res_stalled["ok"])
        self.assertTrue(res_stalled["timed_out"])
        self.assertEqual(res_stalled["exit_code"], 124)
        self.assertIn("Stalled with no output", str(res_stalled.get("error")))

    def test_app_html_bundle_contains_refined_display_rules(self) -> None:
        """确认打包后的 app.html 已包含新的检索无匹配识别与柔和过程自检样式。"""
        self.assertTrue(APP_HTML_PATH.is_file(), "assets/app.html must exist")
        html = APP_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn(".step-row.is-nonzero", html)
        self.assertIn(".cmd-exit-pill", html)
        self.assertIn(".log-warn", html)
        self.assertIn("无匹配：", html)
        self.assertIn("次过程自检", html)
        self.assertNotIn("Command failed (", html)


if __name__ == "__main__":
    unittest.main()
