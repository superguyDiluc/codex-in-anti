---
name: codex-worker-mcp
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using the Codex Worker MCP App so the user sees a live, collapsible Codex-native
  process stream inline in Antigravity, while Antigravity monitors progress and scope
  drift via lightweight probes. Trigger when delegating work to Codex / GPT and the
  `codex_worker` MCP tools (`start_codex_task`, `wait_codex_task`, `probe_codex_task`)
  are available.
---

# Codex Worker MCP Orchestration

Use the `codex_worker` MCP App tools when delegating bounded execution tasks to OpenAI Codex CLI (GPT) so the user gets a live, collapsible Codex-style process viewer directly in Antigravity while Codex completes its full engineering loop uninterrupted.

## Core Architecture & Protocol

1. **Main agent owns orchestration, drift monitoring, Code Review, and final verification**:
   - Antigravity designs the bounded task contract, monitors Codex via lightweight probes, inspects diffs, performs Code Review, and runs final verification checks before reporting completion.
   - Keep `config_mode="isolated"` (default whitelist isolation) and `persist=true` (default) so desktop MCP/plugin configs never pollute worker runs and follow-up `session_id` resumes always succeed.
2. **Safe polling slices (`start_codex_task` + `wait_codex_task`)**:
   - Call `start_codex_task` with `prompt`, `cwd`, and optional `mode` (`write` | `read-only`), `model`, `effort` (`low` | `medium` | `high`), `worktree`, or `session_id`.
   - Background execution uses an activity-aware watchdog (`idle_timeout=900s` of zero stream output) without arbitrary wall-clock cutoffs, ensuring Codex finishes implementation, tests, bug fixes, and structured handoffs end-to-end.
   - Call `wait_codex_task(run_id=...)` to await completion. Each call waits up to a safe slice (`<=120s`, default `90s`, well below Antigravity's `180s` MCP call limit).
   - When `wait_codex_task` returns `[CODEX_IN_PROGRESS]` (`isError=false`), Codex is actively working in the background: inspect the compact pulse (`touched_files`, `active_cmd`, `alerts`) and call `wait_codex_task(run_id=...)` again until `status == "done"`.
3. **Active progress & drift supervision (`probe_codex_task` + `stop_codex_task`)**:
   - Call `probe_codex_task(run_id=..., allowed_paths=[...])` (`<10ms`, non-blocking) whenever you want to audit recent commands/notes, idle time, and whether `touched_files` stayed inside the authorized scope.
   - If `probe_codex_task` reports `drift_detected=true` (out-of-scope file edits) or unrecoverable looping, call `stop_codex_task(run_id=..., reason=...)` to stop the worker cleanly and re-dispatch with tighter constraints.
4. **Side-pane dashboard (`open_codex_panel`) & independent verification**:
   - Call `open_codex_panel` when the user asks to view the Codex Worker monitor or review recent runs.
   - After `wait_codex_task` completes, always inspect `git diff` (or changed files) and run key verification checks yourself before reporting completion.
