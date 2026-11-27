---
name: codex-worker
description: >-
  Delegate bounded coding, debugging, or refactoring tasks to OpenAI Codex CLI (GPT)
  using whitelist config isolation, activity-aware full-loop execution, drift probes,
  optional Git worktree isolation, and structured JSON handoffs. Trigger when the user
  asks to delegate implementation or debugging work to Codex / GPT.
---

# Codex Worker Delegation Skill

Use this skill when Antigravity acts as the **orchestrator, drift supervisor, code reviewer, and final verifier**, and delegates bounded execution tasks to OpenAI Codex CLI (`codex`).

## Core Architecture & Responsibilities

1. **Prefer MCP App tools whenever available**:
   - If the `codex-in-anti_codex_worker` MCP tools (`start_codex_task`, `wait_codex_task`, `probe_codex_task`, `stop_codex_task`) are present in your tool list, always use them first instead of running `codex_run.py` via shell so the user sees the live inline Codex process viewer.
   - `wait_codex_task` uses safe `<=120s` polling slices (default `90s`) and returns a compact non-error `[CODEX_IN_PROGRESS]` pulse while Codex is actively working; repeat `wait_codex_task` until completion, and use `probe_codex_task(run_id, allowed_paths=[...])` to monitor progress and scope drift.
   - Fall back to `codex_run.py` via shell only when the MCP server is unavailable, in terminal-only workflows, or when running `doctor`.
2. **Guarantee full engineering-loop closure**:
   - Both MCP and `codex_run.py` run with an activity-aware watchdog (`--idle-timeout 900`, zero-output deadlock detection) rather than short wall-clock cutoffs, allowing Codex to complete coding, unit tests, lint checks, edge-case fixes, and structured handoffs without mid-test termination.
   - Sessions persist on disk by default (`--persist`), so follow-up `resume` calls with `session_id` retain full reasoning context.
3. **Always use `isolated` whitelist mode by default**:
   - `~/.gemini/config/skills/codex-worker/scripts/codex_run.py` defaults to `--config-mode isolated` (`--ignore-user-config`), extracting `model`, `model_provider`, `model_catalog_json`, `model_context_window`, `service_tier`, `features.fast_mode`, reasoning effort, provider credentials, and shell env policy while ignoring desktop plugins, MCPs, hooks, memories, and chronicle.
4. **Give each file one writer**:
   - Never edit the same files concurrently while Codex is running on them. For parallel tasks in a Git repo, pass `worktree` / `--worktree`.

## Standard CLI Commands (Fallback & Doctor)

### 0. Health Check (`doctor`)
Verify `codex` CLI, auth (`auth.json` or custom provider token), config parsing, schema validity, and `git` availability:
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py doctor
```

### 1. Bounded Implementation Task (Default: `isolated` + `workspace-write` + `--persist` + `--idle-timeout 900`)
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<workdir>" \
  --prompt "Goal: ... Scope: ... Constraints: ... Verification: ..."
```

### 2. Parallel / Clean-Tree Execution with Git Worktree (`--worktree`)
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<git-repo>" \
  --worktree feat-module \
  --prompt "Implement module X and run unit tests."
```

### 3. Multi-Turn Follow-Up (`resume`)
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py resume \
  -C "<workdir>" \
  "<session_id>" \
  --prompt "<follow-up fix or refinement>"
```

### 4. Read-Only Investigation
```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py exec \
  -C "<workdir>" \
  --mode read-only \
  --prompt "Investigate ... and list root causes without modifying files."
```

## Prompting & Post-Run Review Checklist

1. State exact **Goal**, authorized file **Scope**, key **Context**, and concrete **Verification** commands in every delegation prompt.
2. While running via MCP, use `probe_codex_task(run_id, allowed_paths=[...])` to verify Codex stays on track and inside authorized paths; call `stop_codex_task` immediately if out-of-scope drift occurs.
3. After completion, inspect `result.status`, `result.changed_files`, `result.verification`, and `result.risks`, then review `git diff` and re-run critical checks yourself before reporting completion.
