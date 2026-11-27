# codex-in-anti

[简体中文](README.md) | [English](README.en.md)

Orchestrate bounded coding, debugging, and refactoring tasks from Antigravity to OpenAI Codex CLI (GPT) with whitelist config isolation, non-error progress pulses, lightweight drift probes, activity-aware full-loop execution, and an inline native-style process viewer. Maintained fork derived from [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti).

### Key Capabilities

In default `isolated` mode, `codex-in-anti` passes `--ignore-user-config` to skip desktop GUI plugins, heavy third-party MCP servers, hooks, memories, and `chronicle` in `~/.codex/config.toml`. Using Python's standard `tomllib`, it extracts `model`, `model_provider`, `model_catalog_json`, `model_context_window`, `model_reasoning_effort`, `service_tier`, `features.fast_mode`, active provider credentials, and `[shell_environment_policy]` into `-c` flags, while automatically appending a `python3` interpreter hint on POSIX hosts lacking a bare `python` binary.

The MCP server implements a safe polling-slice protocol paired with zero-blocking supervision probes. Each `wait_codex_task` call defaults to a `90s` slice and clamps any requested timeout to `<=120s`, staying comfortably below Antigravity's `180s` per-call deadline. While Codex is actively writing and testing code in the background, `wait_codex_task` returns `isError: false` with a compact 3-to-5 line `[CODEX_IN_PROGRESS]` pulse report, delivering the full structured JSON handoff once the run completes. Antigravity can call `probe_codex_task` (`<10ms`, non-blocking) at any moment to audit idle duration, recent steps, and whether `touched_files` remain within `allowed_paths`, and call `stop_codex_task` to halt runs cleanly upon detecting scope drift.

Background worker processes are guarded by an activity-aware stream watchdog (`idle_timeout = 900s` of zero output before declaring a stall), allowing Codex to complete implementation, unit tests, static checks, edge-case fixes, and structured handoffs end-to-end. Sessions persist on disk by default (`persist = true`) and validate rollout existence prior to `session_id` resume.

The pre-bundled MCP App UI (`assets/app.html`, requiring zero Node.js runtime for users) classifies `rg`/`grep` no-match exits (`exit=1`) and `git diff --quiet`/`test` checks as normal exploration steps, renders recovered mid-run test checks with muted `exit N` pills collapsed by default, and reserves danger-red highlights for terminal failures.

### Quick Start

```bash
git clone https://github.com/superguyDiluc/codex-in-anti.git
cd codex-in-anti
python3 install.py
```

The installer deploys the standalone skill to `~/.gemini/config/skills/codex-worker/`, installs the MCP App plugin to `~/.gemini/config/plugins/codex-in-anti/`, initializes `~/.codex/worker.config.toml` if absent, and runs `codex_run.py doctor` (supporting `auth.json`, custom provider bearer tokens, and `OPENAI_API_KEY`).

### MCP Tools

| Tool | Purpose |
| :--- | :--- |
| `start_codex_task` | Launch a whitelist-isolated Codex run with persistent session state and inline UI timeline |
| `wait_codex_task` | Wait up to a safe `<=120s` slice (`90s` default); emits non-error `[CODEX_IN_PROGRESS]` pulses until completion |
| `probe_codex_task` | Non-blocking `<10ms` probe reporting live activity, recent steps, and `allowed_paths` scope-drift flags |
| `stop_codex_task` | Gracefully stop an active run with an explicit reason when drift or looping is detected |
| `open_codex_panel` | Open the side-pane or full-page live monitor and run history dashboard |

### Development & Tests

```bash
cd plugin/codex-in-anti/ui-src && npm install && npm run build
cd ../../.. && python3 -m unittest discover -s tests -v
```

### License

Released under the [MIT](LICENSE) License.
