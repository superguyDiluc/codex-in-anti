#!/usr/bin/env python3
"""Stdio MCP server & MCP App host for codex-in-anti.

Exposes:
- Model + UI tools: `start_codex_task`, `open_codex_panel`
- Model orchestration & drift-probe tools: `wait_codex_task`, `probe_codex_task`, `stop_codex_task`
- App-only tools (zero model token overhead): `get_run_events`, `list_runs`, `cancel_run`
- UI resource: `ui://codex-in-anti/app.html` (MIME `text/html;profile=mcp-app`)

Communication & Lifecycle Protocol:
1. Single `wait_codex_task` calls clamp blocking wait slices to <= 120s (default 90s), safely below
   Antigravity's 180s MCP tool-call ceiling so host `context deadline exceeded` never fires.
2. When Codex is still actively working (`status == "running"`), `wait_codex_task` returns
   `isError=False` with a compact 3-line pulse report instead of dumping full state JSON as an error.
3. Background execution uses an activity-aware watchdog (`idle_timeout`, default 900s, floor 600s)
   without premature wall-clock truncation, letting Codex finish code, tests, fixes, and handoffs.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
APP_URI = "ui://codex-in-anti/app.html"

# 单次 MCP 阻塞等待协议窗口：默认 90s，最大钳制 120s（远低于宿主 180s 硬上限）
DEFAULT_WAIT_SLICE_SEC = 90
MAX_MCP_WAIT_SLICE_SEC = 120

# 后台活跃心跳死锁保护：默认 900s 完全无事件输出才判定卡死，保底 600s；安全总时长兜底 7200s
DEFAULT_IDLE_TIMEOUT_SEC = 900
MIN_IDLE_TIMEOUT_SEC = 600
MAX_SAFETY_WALL_SEC = 7200
STALL_WARNING_IDLE_SEC = 120


def load_codex_run_module() -> Any:
    """Import `codex_run.py` from sibling server directory or source repo."""
    candidates = [
        SERVER_DIR / "codex_run.py",
        PLUGIN_ROOT.parent.parent / "skill" / "codex-worker" / "scripts" / "codex_run.py",
    ]
    for path in candidates:
        if path.is_file():
            spec = importlib.util.spec_from_file_location("codex_run", path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                schema_candidates = [
                    SERVER_DIR / "handoff_schema.json",
                    path.parent.parent / "resources" / "handoff_schema.json",
                ]
                for schema_path in schema_candidates:
                    if schema_path.is_file():
                        mod.DEFAULT_SCHEMA = schema_path
                        break
                return mod
    raise FileNotFoundError("Could not locate codex_run.py for codex-in-anti MCP server.")


codex_run = load_codex_run_module()
strip_shell_wrapper = codex_run.strip_shell_wrapper
is_structured_handoff_text = codex_run.is_structured_handoff_text
normalize_rel_path = codex_run.normalize_rel_path
truncate_text = codex_run.truncate_text


def _is_pid_alive(pid: int | None) -> bool:
    """Return True if a process ID appears to be alive on the host OS."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return os.name == "nt"


def load_app_html() -> str:
    """Load the single-file MCP App HTML bundle."""
    env_override = os.environ.get("CODEX_APP_HTML")
    candidates = [
        Path(env_override).expanduser() if env_override else None,
        PLUGIN_ROOT / "assets" / "app.html",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return (
        "<!doctype html><html><body><p>Codex Worker UI asset missing "
        "(expected assets/app.html).</p></body></html>"
    )


def safe_parse_handoff(raw_text: str) -> Any:
    """Parse JSON handoff if valid, otherwise return raw text."""
    stripped = raw_text.strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return stripped


def compute_out_of_scope_files(
    touched_files: list[str],
    allowed_paths: list[str] | None,
    cwd: str,
) -> list[str]:
    """比对已修改文件与允许范围前缀，识别越界修改（漂移信号）。"""
    if not allowed_paths:
        return []
    normalized_prefixes: list[str] = []
    for raw_prefix in allowed_paths:
        if not isinstance(raw_prefix, str) or not raw_prefix.strip():
            continue
        rel = normalize_rel_path(raw_prefix.strip(), cwd).strip("/")
        normalized_prefixes.append(rel)
    if not normalized_prefixes:
        return []

    out_of_scope: list[str] = []
    for fpath in touched_files:
        clean_f = fpath.strip("/")
        matched = any(
            clean_f == pref or clean_f.startswith(pref + "/") or pref == "."
            for pref in normalized_prefixes
        )
        if not matched:
            out_of_scope.append(fpath)
    return out_of_scope


@dataclass
class RunState:
    run_id: str
    cwd: str
    mode: str
    config_mode: str
    model: str | None
    effort: str | None
    prompt: str
    persist: bool = True
    resume_session_id: str | None = None
    worktree: dict[str, str] | None = None
    status: str = "running"  # running | done | error | cancelled
    started_at: float = field(default_factory=time.time)
    last_activity_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    duration_sec: float | None = None
    exit_code: int | None = None
    session_id: str | None = None
    tokens_used: int | None = None
    usage: dict[str, int] = field(
        default_factory=lambda: {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
    )
    saw_usage: bool = False
    touched_files: list[str] = field(default_factory=list)
    command_count: int = 0
    reconnect_count: int = 0
    active_command: str | None = None
    last_commentary: str = ""
    result: Any = None
    error: str | None = None
    log_file: str = ""
    output_file: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    seq: int = 0
    last_agent_message: str = ""
    process: subprocess.Popen[str] | None = field(default=None, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def protocol_state(self, now: float | None = None) -> str:
        ts = now if now is not None else time.time()
        if self.status == "running":
            idle = max(0.0, ts - self.last_activity_at)
            return "running_stalled_warning" if idle >= STALL_WARNING_IDLE_SEC else "running_in_progress"
        if self.status == "done" and (self.exit_code == 0 or self.exit_code is None):
            if isinstance(self.result, dict) and self.result.get("status") in ("partial", "blocked"):
                return f"completed_{self.result.get('status')}"
            return "completed_ok"
        if self.status == "cancelled":
            return "cancelled"
        return "failed"

    def to_summary_dict(self) -> dict[str, Any]:
        now = time.time()
        elapsed = (
            self.duration_sec
            if self.duration_sec is not None
            else round(max(0.0, now - self.started_at), 2)
        )
        idle = (
            0.0
            if self.status != "running"
            else round(max(0.0, now - self.last_activity_at), 2)
        )
        is_completed_ok = self.status == "done" and (self.exit_code == 0 or self.exit_code is None)
        return {
            "run_id": self.run_id,
            "source": "mcp",
            "protocol_state": self.protocol_state(now),
            "ok": is_completed_ok,
            "status": self.status,
            "cwd": self.cwd,
            "mode": self.mode,
            "config_mode": self.config_mode,
            "persist": self.persist,
            "model": self.model,
            "effort": self.effort,
            "prompt_preview": self.prompt[:180],
            "started_at": self.started_at,
            "last_activity_at": self.last_activity_at,
            "finished_at": self.finished_at,
            "elapsed_sec": elapsed,
            "idle_sec": idle,
            "duration_sec": self.duration_sec,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "tokens_used": self.tokens_used,
            "usage": self.usage if self.saw_usage else None,
            "touched_files": list(self.touched_files),
            "command_count": self.command_count,
            "reconnect_count": self.reconnect_count,
            "active_command": self.active_command,
            "last_commentary": self.last_commentary,
            "worktree": self.worktree,
            "result": self.result,
            "error": self.error,
            "log_file": self.log_file,
            "output_file": self.output_file,
        }


def build_probe_snapshot(
    summary: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    recent_steps: int = 6,
    allowed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """构建轻量级进度与防漂移探针快照，避免冗余字段污染主模型上下文。"""
    cwd = str(summary.get("cwd") or ".")
    touched = list(summary.get("touched_files") or [])
    if not touched:
        for ev in events:
            if ev.get("kind") == "file_change":
                for c in ev.get("changes") or []:
                    if isinstance(c, dict) and c.get("path"):
                        rel = normalize_rel_path(str(c["path"]), cwd)
                        if rel and rel not in touched:
                            touched.append(rel)
        res_obj = summary.get("result")
        if not touched and isinstance(res_obj, dict):
            for fp in res_obj.get("changed_files") or []:
                if isinstance(fp, str) and fp.strip():
                    rel = normalize_rel_path(fp.strip(), cwd)
                    if rel and rel not in touched:
                        touched.append(rel)

    cmd_count = int(summary.get("command_count") or 0)
    if cmd_count == 0 and events:
        cmd_count = sum(
            1
            for ev in events
            if ev.get("kind") == "command" and ev.get("exit_code") is not None
        )

    out_of_scope = compute_out_of_scope_files(touched, allowed_paths, cwd)

    # 提取最近 N 条关键活动（命令执行、文件修改、阶段说明、告警）
    recent_items: list[str] = []
    recent_Repeated_cmds: list[str] = []
    for ev in reversed(events):
        kind = ev.get("kind")
        if kind == "command":
            dc = truncate_text(str(ev.get("display_command") or ev.get("command") or ""), 90)
            st = ev.get("status")
            ec = ev.get("exit_code")
            tag = "running" if (st == "in_progress" or ec is None) else f"exit={ec}"
            recent_items.append(f"[cmd {tag}] {dc}")
            if ec not in (None, 0):
                recent_Repeated_cmds.append(dc)
        elif kind == "file_change":
            paths = [
                normalize_rel_path(str(c.get("path") or ""), cwd)
                for c in (ev.get("changes") or [])
                if isinstance(c, dict)
            ]
            if paths:
                recent_items.append(f"[edit] {', '.join(paths[:4])}")
        elif kind == "commentary":
            txt = truncate_text(str(ev.get("text") or ""), 110)
            if txt:
                recent_items.append(f"[note] {txt}")
        elif kind in ("warning", "error"):
            msg = truncate_text(str(ev.get("message") or ev.get("text") or ""), 110)
            if msg:
                recent_items.append(f"[{kind}] {msg}")
        if len(recent_items) >= recent_steps:
            break
    recent_items.reverse()

    drift_signals: list[str] = []
    if out_of_scope:
        drift_signals.append(f"out_of_scope_edits: {', '.join(out_of_scope)}")
    if summary.get("mode") == "read-only" and touched:
        drift_signals.append(f"unexpected_edits_in_read_only: {', '.join(touched)}")
    idle_sec = float(summary.get("idle_sec") or 0.0)
    if summary.get("status") == "running" and idle_sec >= STALL_WARNING_IDLE_SEC:
        drift_signals.append(f"no_stream_output_for_{idle_sec:.0f}s")
    if len(recent_Repeated_cmds) >= 4 and len(set(recent_Repeated_cmds[:4])) <= 2:
        drift_signals.append("repeated_nonzero_commands")

    return {
        "run_id": summary.get("run_id"),
        "protocol_state": summary.get("protocol_state") or summary.get("status"),
        "status": summary.get("status"),
        "ok": summary.get("ok"),
        "elapsed_sec": summary.get("elapsed_sec"),
        "idle_sec": idle_sec,
        "session_id": summary.get("session_id"),
        "tokens_used": summary.get("tokens_used"),
        "command_count": cmd_count,
        "reconnect_count": summary.get("reconnect_count", 0),
        "active_command": summary.get("active_command"),
        "last_commentary": summary.get("last_commentary") or None,
        "touched_files": touched,
        "out_of_scope_files": out_of_scope,
        "drift_detected": bool(out_of_scope)
        or (summary.get("mode") == "read-only" and bool(touched)),
        "drift_signals": drift_signals,
        "recent_activity": recent_items,
        "error": summary.get("error"),
    }


def format_running_pulse_text(probe: dict[str, Any], wait_slice_sec: int) -> str:
    """将运行中状态格式化为 3~5 行高信噪比脉搏文本，避免向主模型对话历史倾倒大段 JSON。"""
    rid = probe.get("run_id")
    pstate = probe.get("protocol_state")
    elapsed = probe.get("elapsed_sec")
    idle = probe.get("idle_sec")
    cmds = probe.get("command_count", 0)
    touched = probe.get("touched_files") or []
    tok = probe.get("tokens_used")
    tok_part = f" tokens={tok}" if isinstance(tok, int) else ""

    lines = [
        f"[CODEX_IN_PROGRESS] run_id={rid} state={pstate} elapsed={elapsed}s idle={idle}s "
        f"waited={wait_slice_sec}s commands={cmds} touched_files={len(touched)}{tok_part}"
    ]
    if touched:
        preview_files = ", ".join(touched[:8])
        more = f" (+{len(touched) - 8} more)" if len(touched) > 8 else ""
        lines.append(f"files: {preview_files}{more}")

    active_cmd = probe.get("active_command")
    last_note = probe.get("last_commentary")
    recent = probe.get("recent_activity") or []
    if active_cmd:
        lines.append(f"active_cmd: {truncate_text(str(active_cmd), 120)}")
    elif recent:
        lines.append(f"latest: {recent[-1]}")
    if last_note:
        lines.append(f"latest_note: {truncate_text(str(last_note), 140)}")

    signals = probe.get("drift_signals") or []
    if signals:
        lines.append(f"alerts: {'; '.join(signals)}")

    lines.append(
        f"next: Codex is still working in background. Call wait_codex_task(run_id={rid!r}) to continue waiting, "
        f"probe_codex_task(run_id={rid!r}) to inspect recent steps/scope, or stop_codex_task(run_id={rid!r}) if drifting."
    )
    return "\n".join(lines)


def format_probe_report_text(probe: dict[str, Any]) -> str:
    """格式化 `probe_codex_task` 的紧凑诊断文本。"""
    rid = probe.get("run_id")
    status = probe.get("status")
    pstate = probe.get("protocol_state")
    elapsed = probe.get("elapsed_sec")
    idle = probe.get("idle_sec")
    cmds = probe.get("command_count", 0)
    drift = probe.get("drift_detected")
    touched = probe.get("touched_files") or []

    lines = [
        f"[CODEX_PROBE] run_id={rid} status={status} ({pstate}) elapsed={elapsed}s idle={idle}s "
        f"commands={cmds} drift_detected={drift}"
    ]
    lines.append(
        f"touched_files ({len(touched)}): {', '.join(touched[:12]) if touched else '(none)'}"
        + (f" (+{len(touched) - 12} more)" if len(touched) > 12 else "")
    )
    signals = probe.get("drift_signals") or []
    if signals:
        lines.append(f"drift_signals: {'; '.join(signals)}")
    recent = probe.get("recent_activity") or []
    if recent:
        lines.append("recent_activity:")
        for item in recent:
            lines.append(f"  - {item}")
    if probe.get("error"):
        lines.append(f"error: {probe['error']}")
    return "\n".join(lines)


class RunManager:
    """Thread-safe manager for live and persisted Codex runs."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.runs_dir = data_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._runs: dict[str, RunState] = {}
        self._lock = threading.Lock()

    def _state_path(self, run_id: str) -> Path:
        return self.runs_dir / run_id / "state.json"

    def _persist_state(self, state: RunState) -> None:
        payload = state.to_summary_dict()
        payload["events"] = state.events
        payload["seq"] = state.seq
        target = self._state_path(state.run_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, target)

    def _load_persisted_state(self, run_id: str) -> dict[str, Any] | None:
        path = self._state_path(run_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def start_run(self, params: dict[str, Any]) -> RunState:
        prompt = str(params.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("'prompt' is required.")

        raw_cwd = str(params.get("cwd") or ".").strip()
        initial_cwd = Path(raw_cwd).expanduser().resolve()
        if not initial_cwd.is_dir():
            raise ValueError(f"Working directory does not exist: {initial_cwd}")

        mode = str(params.get("mode") or "write")
        if mode not in ("write", "read-only"):
            raise ValueError("'mode' must be 'write' or 'read-only'.")

        requested_config_mode = str(params.get("config_mode") or "isolated")
        if requested_config_mode not in ("isolated", "profile", "inherit"):
            raise ValueError("'config_mode' must be 'isolated', 'profile', or 'inherit'.")

        model = params.get("model")
        model_str = str(model).strip() if isinstance(model, str) and model.strip() else None
        effort = params.get("effort")
        effort_str = str(effort).strip() if isinstance(effort, str) and effort.strip() else None

        # 默认开启持久化，确保后续需要补充修订时可凭 session_id 无缝恢复上下文
        persist_param = params.get("persist")
        persist = True if persist_param is None else bool(persist_param)

        resume_sid = params.get("session_id")
        resume_sid_str = (
            str(resume_sid).strip() if isinstance(resume_sid, str) and resume_sid.strip() else None
        )

        codex_home = codex_run.get_codex_home()
        if resume_sid_str and not codex_run.has_session_rollout(codex_home, resume_sid_str):
            raise ValueError(
                f"Cannot resume session_id={resume_sid_str!r}: session rollout file not found on disk "
                "(likely started earlier with persist=False). Start a fresh task without session_id."
            )

        worktree_arg = params.get("worktree")

        # 活跃心跳死锁超时：兼容旧参数 `timeout`，保底不低于 MIN_IDLE_TIMEOUT_SEC，杜绝中途误杀活跃任务
        raw_idle = params.get("idle_timeout") or params.get("timeout")
        idle_timeout = (
            max(MIN_IDLE_TIMEOUT_SEC, int(raw_idle))
            if raw_idle is not None
            else DEFAULT_IDLE_TIMEOUT_SEC
        )
        raw_max_wall = params.get("max_wall_time")
        max_wall_time = (
            max(idle_timeout, int(raw_max_wall))
            if raw_max_wall is not None and int(raw_max_wall) > 0
            else MAX_SAFETY_WALL_SEC
        )

        run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        log_file = run_dir / "codex.log"
        output_file = run_dir / "output.json"

        effective_config_mode = codex_run.resolve_config_mode(
            requested_config_mode, no_worker_profile=False, quiet=True
        )
        codex_bin = codex_run.find_codex_bin()

        worktree_info: dict[str, str] | None = None
        cwd = initial_cwd
        if worktree_arg is not None and not resume_sid_str:
            wt_name = (
                str(worktree_arg).strip()
                if isinstance(worktree_arg, str) and str(worktree_arg).strip()
                else None
            )
            worktree_info = codex_run.create_isolated_worktree(initial_cwd, wt_name, run_id)
            cwd = Path(worktree_info["path"])

        ns = argparse.Namespace(
            model=model_str,
            effort=effort_str,
            search=False,
            add_dir=[],
            persist=persist,
            raw=False,
        )
        cmd = [codex_bin, "exec"]
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        isolated_meta = codex_run.append_codex_flags(
            cmd,
            ns,
            cwd,
            output_file,
            config_mode=effective_config_mode,
            codex_home=codex_home,
            sandbox=sandbox,
            allow_ephemeral=(resume_sid_str is None),
            allow_schema=True,
            allow_extra_dirs=True,
            allow_search=False,
            allow_json=True,
            check_git=True,
        )
        if resume_sid_str:
            cmd.extend(["resume", resume_sid_str, prompt])
        else:
            cmd.append(prompt)

        resolved_model = (
            model_str
            or (
                isolated_meta.get("model")
                if isinstance(isolated_meta.get("model"), str)
                else None
            )
        )

        now = time.time()
        state = RunState(
            run_id=run_id,
            cwd=str(cwd),
            mode=mode,
            config_mode=effective_config_mode,
            model=resolved_model,
            effort=effort_str,
            prompt=prompt,
            persist=persist,
            resume_session_id=resume_sid_str,
            worktree=worktree_info,
            started_at=now,
            last_activity_at=now,
            log_file=str(log_file),
            output_file=str(output_file),
        )
        with self._lock:
            self._runs[run_id] = state
        with state.lock:
            self._persist_state(state)

        thread = threading.Thread(
            target=self._execute_worker,
            args=(state, cmd, log_file, output_file, idle_timeout, max_wall_time),
            daemon=True,
        )
        thread.start()
        return state

    def _append_event(self, state: RunState, event_payload: dict[str, Any]) -> None:
        state.seq += 1
        event_payload["seq"] = state.seq
        event_payload.setdefault("ts", round(time.time() - state.started_at, 2))
        state.events.append(event_payload)

    def _execute_worker(
        self,
        state: RunState,
        cmd: list[str],
        log_file: Path,
        output_file: Path,
        idle_timeout: int,
        max_wall_time: int,
    ) -> None:
        env = codex_run.build_exec_env()
        timed_out = False
        timeout_reason = ""
        stop_watchdog = threading.Event()
        log_lines: list[str] = []

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
        except Exception as exc:
            with state.lock:
                state.status = "error"
                state.error = f"Failed to launch codex CLI: {exc}"
                state.finished_at = time.time()
                state.duration_sec = round(state.finished_at - state.started_at, 2)
                state.exit_code = 1
                self._append_event(state, {"kind": "error", "message": state.error})
                self._persist_state(state)
                state.done_event.set()
            return

        with state.lock:
            state.process = proc

        def watchdog_loop() -> None:
            nonlocal timed_out, timeout_reason
            while not stop_watchdog.wait(2.0):
                if proc.poll() is not None:
                    return
                now = time.time()
                with state.lock:
                    if state.status == "cancelled":
                        return
                    idle_elapsed = now - state.last_activity_at
                    wall_elapsed = now - state.started_at

                if idle_timeout > 0 and idle_elapsed >= idle_timeout:
                    timed_out = True
                    timeout_reason = f"Stalled with no output for {idle_timeout}s"
                elif max_wall_time > 0 and wall_elapsed >= max_wall_time:
                    timed_out = True
                    timeout_reason = f"Exceeded safety wall-clock limit of {max_wall_time}s"

                if timed_out:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return

        watchdog = threading.Thread(target=watchdog_loop, daemon=True)
        watchdog.start()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                with state.lock:
                    state.last_activity_at = time.time()
                log_lines.append(raw_line)
                stripped = raw_line.strip()
                if not stripped:
                    continue

                if stripped.startswith("{"):
                    try:
                        evt = json.loads(stripped)
                    except json.JSONDecodeError:
                        evt = None
                    if isinstance(evt, dict):
                        self._handle_json_event(state, evt)
                        continue

                if "ERROR" in stripped or "fatal" in stripped.lower():
                    with state.lock:
                        self._append_event(state, {"kind": "log", "text": stripped})
                        self._persist_state(state)

            if timed_out and proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            else:
                proc.wait()
        except Exception as exc:
            with state.lock:
                state.error = str(exc)
                self._append_event(state, {"kind": "error", "message": str(exc)})
        finally:
            stop_watchdog.set()
            if proc.stdout is not None:
                proc.stdout.close()

        log_file.write_text("".join(log_lines), encoding="utf-8")

        raw_output = output_file.read_text(encoding="utf-8").strip() if output_file.is_file() else ""
        if not raw_output and state.last_agent_message:
            raw_output = state.last_agent_message.strip()
        parsed_result = safe_parse_handoff(raw_output) if raw_output else None

        with state.lock:
            state.process = None
            state.active_command = None
            state.finished_at = time.time()
            state.duration_sec = round(state.finished_at - state.started_at, 2)
            state.exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 1)
            state.result = parsed_result
            if state.saw_usage:
                state.tokens_used = (
                    state.usage["input_tokens"] + state.usage["output_tokens"]
                )
            if state.status != "cancelled":
                if timed_out:
                    state.status = "error"
                    state.error = timeout_reason
                    self._append_event(state, {"kind": "error", "message": state.error})
                elif state.exit_code == 0:
                    state.status = "done"
                    # 若运行期间出现过短暂网络重连但最终成功退出，清空陈旧瞬态错误
                    state.error = None
                else:
                    state.status = "error"
                    if not state.error:
                        state.error = f"codex exited with code {state.exit_code}"
            self._persist_state(state)
            state.done_event.set()

    def _handle_json_event(self, state: RunState, evt: dict[str, Any]) -> None:
        etype = evt.get("type")
        with state.lock:
            state.last_activity_at = time.time()
            if etype == "thread.started":
                tid = evt.get("thread_id")
                if isinstance(tid, str) and tid:
                    state.session_id = tid
                    self._append_event(state, {"kind": "session", "session_id": tid})
            elif etype in ("item.started", "item.completed"):
                item = evt.get("item") or {}
                item_id = str(item.get("id") or "")
                itype = str(item.get("type") or "")
                if itype == "command_execution":
                    raw_cmd = str(item.get("command") or "")
                    disp_cmd = strip_shell_wrapper(raw_cmd)
                    cmd_status = str(item.get("status") or "")
                    exit_code = item.get("exit_code")
                    if etype == "item.started" or cmd_status == "in_progress" or exit_code is None:
                        state.active_command = disp_cmd
                    else:
                        state.command_count += 1
                        if state.active_command == disp_cmd:
                            state.active_command = None
                    self._append_event(
                        state,
                        {
                            "kind": "command",
                            "item_id": item_id,
                            "command": raw_cmd,
                            "display_command": disp_cmd,
                            "status": cmd_status,
                            "exit_code": exit_code,
                            "output": str(item.get("aggregated_output") or "")[:12000],
                        },
                    )
                elif itype == "file_change":
                    changes = item.get("changes") or []
                    norm_changes = [
                        {
                            "path": str(c.get("path") or ""),
                            "kind": str(c.get("kind") or "modify"),
                        }
                        for c in changes
                        if isinstance(c, dict)
                    ]
                    for change in norm_changes:
                        rel_p = normalize_rel_path(change["path"], state.cwd)
                        if rel_p and rel_p not in state.touched_files:
                            state.touched_files.append(rel_p)
                    self._append_event(
                        state,
                        {
                            "kind": "file_change",
                            "item_id": item_id,
                            "status": str(item.get("status") or ""),
                            "changes": norm_changes,
                        },
                    )
                elif itype == "agent_message":
                    text = str(item.get("text") or "")
                    state.last_agent_message = text
                    if text.strip() and not is_structured_handoff_text(text):
                        state.last_commentary = text.strip()
                        self._append_event(
                            state,
                            {
                                "kind": "commentary",
                                "item_id": item_id,
                                "text": text.strip(),
                            },
                        )
            elif etype == "turn.completed":
                u = evt.get("usage") or {}
                if isinstance(u, dict):
                    state.saw_usage = True
                    in_t = int(u.get("input_tokens") or 0)
                    c_t = int(u.get("cached_input_tokens") or 0)
                    out_t = int(u.get("output_tokens") or 0)
                    r_t = int(u.get("reasoning_output_tokens") or 0)
                    state.usage["input_tokens"] += in_t
                    state.usage["cached_input_tokens"] += c_t
                    state.usage["output_tokens"] += out_t
                    state.usage["reasoning_output_tokens"] += r_t
                    state.tokens_used = (
                        state.usage["input_tokens"] + state.usage["output_tokens"]
                    )
                    self._append_event(
                        state,
                        {
                            "kind": "turn_done",
                            "usage": {
                                "input_tokens": in_t,
                                "cached_input_tokens": c_t,
                                "output_tokens": out_t,
                                "reasoning_output_tokens": r_t,
                            },
                        },
                    )
            elif etype in ("error", "turn.failed"):
                err_obj = evt.get("error")
                msg = str(
                    evt.get("message")
                    or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                    or json.dumps(evt, ensure_ascii=False)
                )
                # 网络流重连属于可恢复瞬态事件，记录为 warning 避免污染 state.error 与红色错误框
                if msg.startswith("Reconnecting..."):
                    state.reconnect_count += 1
                    self._append_event(state, {"kind": "warning", "message": msg})
                else:
                    state.error = msg
                    self._append_event(state, {"kind": "error", "message": state.error})
            self._persist_state(state)

    def _normalize_persisted_state(self, data: dict[str, Any]) -> dict[str, Any]:
        """Normalize external/persisted state snapshots and detect dead external CLI processes."""
        if data.get("status") == "running":
            raw_pid = data.get("pid")
            pid = raw_pid if isinstance(raw_pid, int) else None
            if _is_pid_alive(pid):
                now = time.time()
                started_at = data.get("started_at")
                if isinstance(started_at, (int, float)):
                    data["elapsed_sec"] = round(max(0.0, now - float(started_at)), 2)
                last_act = data.get("last_activity_at") or started_at
                if isinstance(last_act, (int, float)):
                    idle = round(max(0.0, now - float(last_act)), 2)
                    data["idle_sec"] = idle
                    data["protocol_state"] = (
                        "running_stalled_warning"
                        if idle >= STALL_WARNING_IDLE_SEC
                        else "running_in_progress"
                    )
            else:
                data["status"] = "error"
                data["protocol_state"] = "failed"
                data["ok"] = False
                data["error"] = "External CLI process exited unexpectedly."
        elif "protocol_state" not in data:
            st = data.get("status")
            data["protocol_state"] = (
                "completed_ok" if st == "done" else ("cancelled" if st == "cancelled" else "failed")
            )
        return data

    def wait_run(self, run_id: str, wait_slice_sec: int = DEFAULT_WAIT_SLICE_SEC) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """按安全轮询切片等待任务：若完成则返回完整摘要；若仍在运行则返回紧凑探针快照且不报错。"""
        effective_wait = max(1, min(MAX_MCP_WAIT_SLICE_SEC, int(wait_slice_sec)))

        with self._lock:
            state = self._runs.get(run_id)
        if state is None:
            persisted = self._load_persisted_state(run_id)
            if persisted is not None:
                events = list(persisted.pop("events", None) or [])
                persisted.pop("seq", None)
                norm = self._normalize_persisted_state(persisted)
                if norm.get("status") == "running":
                    deadline = time.monotonic() + effective_wait
                    while time.monotonic() < deadline:
                        time.sleep(1.0)
                        latest = self._load_persisted_state(run_id)
                        if latest is None:
                            break
                        events = list(latest.pop("events", None) or [])
                        latest.pop("seq", None)
                        norm = self._normalize_persisted_state(latest)
                        if norm.get("status") != "running":
                            return norm, None
                    norm["wait_slice_elapsed"] = True
                    norm["waited_sec"] = effective_wait
                    probe = build_probe_snapshot(norm, events)
                    return norm, probe
                return norm, None
            raise ValueError(f"Unknown run_id: {run_id}")

        finished = state.done_event.wait(timeout=effective_wait)
        with state.lock:
            summary = state.to_summary_dict()
            events_copy = list(state.events)
        if not finished and summary.get("status") == "running":
            summary["wait_slice_elapsed"] = True
            summary["waited_sec"] = effective_wait
            probe = build_probe_snapshot(summary, events_copy)
            return summary, probe
        return summary, None

    def probe_run(
        self,
        run_id: str,
        *,
        recent_steps: int = 6,
        allowed_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """零阻塞探针：立即返回当前活跃度、最近操作步骤与修改范围越界信号。"""
        clamped_steps = max(1, min(25, int(recent_steps)))
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            with state.lock:
                summary = state.to_summary_dict()
                events_copy = list(state.events)
            return build_probe_snapshot(
                summary,
                events_copy,
                recent_steps=clamped_steps,
                allowed_paths=allowed_paths,
            )

        persisted = self._load_persisted_state(run_id)
        if persisted is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        events = list(persisted.pop("events", None) or [])
        persisted.pop("seq", None)
        norm = self._normalize_persisted_state(persisted)
        return build_probe_snapshot(
            norm,
            events,
            recent_steps=clamped_steps,
            allowed_paths=allowed_paths,
        )

    def get_run_events(self, run_id: str, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            with state.lock:
                summary = state.to_summary_dict()
                events = [ev for ev in state.events if int(ev.get("seq", 0)) > since_seq]
                latest_seq = state.seq
            summary["events"] = events
            summary["latest_seq"] = latest_seq
            return summary

        persisted = self._load_persisted_state(run_id)
        if persisted is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        persisted = self._normalize_persisted_state(persisted)
        all_events = persisted.pop("events", [])
        latest_seq = int(persisted.pop("seq", len(all_events)))
        persisted["events"] = [ev for ev in all_events if int(ev.get("seq", 0)) > since_seq]
        persisted["latest_seq"] = latest_seq
        return persisted

    def list_runs(self, limit: int = 25) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        with self._lock:
            active_states = list(self._runs.values())
        for state in active_states:
            with state.lock:
                seen[state.run_id] = state.to_summary_dict()

        if self.runs_dir.is_dir():
            for child in sorted(self.runs_dir.iterdir(), reverse=True):
                if child.name in seen or not child.is_dir():
                    continue
                persisted = self._load_persisted_state(child.name)
                if persisted is not None:
                    persisted = self._normalize_persisted_state(persisted)
                    persisted.pop("events", None)
                    persisted.pop("seq", None)
                    seen[child.name] = persisted
                if len(seen) >= limit * 2:
                    break

        items = sorted(seen.values(), key=lambda r: float(r.get("started_at") or 0), reverse=True)
        return items[:limit]

    def cancel_run(self, run_id: str, reason: str | None = None) -> dict[str, Any]:
        cancel_msg = (
            f"Stopped by orchestrator: {reason.strip()}"
            if isinstance(reason, str) and reason.strip()
            else "Cancelled by user."
        )
        with self._lock:
            state = self._runs.get(run_id)
        if state is None:
            persisted = self._load_persisted_state(run_id)
            if persisted is None:
                raise ValueError(f"Unknown run_id: {run_id}")
            if persisted.get("status") == "running":
                pid = persisted.get("pid")
                if isinstance(pid, int) and _is_pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                persisted["status"] = "cancelled"
                persisted["protocol_state"] = "cancelled"
                persisted["ok"] = False
                persisted["error"] = cancel_msg
                events = persisted.get("events")
                if isinstance(events, list):
                    next_seq = int(persisted.get("seq") or len(events)) + 1
                    events.append({"kind": "error", "message": cancel_msg, "seq": next_seq})
                    persisted["seq"] = next_seq
                target = self._state_path(run_id)
                tmp_path = target.with_suffix(".json.tmp")
                tmp_path.write_text(
                    json.dumps(persisted, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(tmp_path, target)
            persisted.pop("events", None)
            persisted.pop("seq", None)
            return persisted

        with state.lock:
            proc = state.process
            if state.status != "running" or proc is None:
                return state.to_summary_dict()
            state.status = "cancelled"
            state.error = cancel_msg
            self._append_event(state, {"kind": "error", "message": cancel_msg})
            self._persist_state(state)

        try:
            proc.terminate()
        except OSError:
            pass
        return state.to_summary_dict()


TOOLS_DEF: list[dict[str, Any]] = [
    {
        "name": "start_codex_task",
        "title": "Run Codex Worker",
        "description": (
            "Start a bounded OpenAI Codex CLI task in the background with whitelist config "
            "isolation and render a live Codex-style process timeline inline. Sessions persist "
            "by default and run with an activity-aware watchdog (no premature wall-clock cutoff) "
            "so Codex completes coding, tests, fixes, and handoff cleanly. Follow up with "
            "wait_codex_task(run_id) and probe_codex_task(run_id)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt", "cwd"],
            "properties": {
                "prompt": {"type": "string", "description": "Bounded task prompt for Codex."},
                "cwd": {"type": "string", "description": "Absolute working directory path."},
                "mode": {
                    "type": "string",
                    "enum": ["write", "read-only"],
                    "default": "write",
                    "description": "Sandbox policy: workspace-write or read-only.",
                },
                "config_mode": {
                    "type": "string",
                    "enum": ["isolated", "profile", "inherit"],
                    "default": "isolated",
                    "description": "Config isolation mode (default: isolated whitelist).",
                },
                "model": {"type": "string", "description": "Optional Codex model override."},
                "effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Reasoning effort override.",
                },
                "worktree": {
                    "type": "string",
                    "description": "Optional Git worktree name to isolate changes on a new branch.",
                },
                "persist": {
                    "type": "boolean",
                    "default": True,
                    "description": "Persist Codex session on disk so follow-up resume works reliably (default: true).",
                },
                "session_id": {
                    "type": "string",
                    "description": "Existing persisted session_id to resume instead of starting fresh.",
                },
                "idle_timeout": {
                    "type": "integer",
                    "default": DEFAULT_IDLE_TIMEOUT_SEC,
                    "description": "Inactivity deadlock timeout in seconds when Codex emits zero output (default: 900, floor: 600).",
                },
                "timeout": {
                    "type": "integer",
                    "default": DEFAULT_IDLE_TIMEOUT_SEC,
                    "description": "Alias for idle_timeout (minimum 600s; active runs are never killed mid-progress).",
                },
            },
        },
        "_meta": {"ui": {"resourceUri": APP_URI}},
    },
    {
        "name": "wait_codex_task",
        "title": "Wait for Codex Worker",
        "description": (
            "Wait up to a safe polling slice (default 90s, clamped <= 120s to stay below host "
            "180s limits) for a Codex run. If Codex is still actively working, returns a compact "
            "non-error [CODEX_IN_PROGRESS] pulse; when finished, returns the full handoff JSON."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string", "description": "Run ID returned by start_codex_task."},
                "timeout": {
                    "type": "integer",
                    "default": DEFAULT_WAIT_SLICE_SEC,
                    "description": "Polling slice in seconds (default: 90, automatically clamped to <= 120).",
                },
            },
        },
    },
    {
        "name": "probe_codex_task",
        "title": "Probe Codex Progress & Drift",
        "description": (
            "Non-blocking lightweight probe (<10ms) for the orchestrator to inspect a Codex run's "
            "live progress, idle time, touched files, recent steps, and out-of-scope drift signals."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string", "description": "Run ID to inspect."},
                "allowed_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of allowed relative paths/directories; edits outside these flag drift_detected=true.",
                },
                "recent_steps": {
                    "type": "integer",
                    "default": 6,
                    "description": "Number of recent commands/notes to include (default: 6, max: 25).",
                },
            },
        },
    },
    {
        "name": "stop_codex_task",
        "title": "Stop Codex Worker",
        "description": (
            "Gracefully terminate an active Codex run when probe_codex_task detects scope drift "
            "or unrecoverable looping."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string", "description": "Run ID to terminate."},
                "reason": {
                    "type": "string",
                    "description": "Concise reason for stopping (e.g. scope drift detected).",
                },
            },
        },
    },
    {
        "name": "open_codex_panel",
        "title": "Codex Worker",
        "description": (
            "Open the Codex Worker live monitor and run history viewer in the side pane or "
            "full-page view."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "Optional run_id to focus initially.",
                }
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Codex Worker"},
                    {"type": "global", "title": "Codex Worker"},
                ]
            },
        },
    },
    {
        "name": "get_run_events",
        "title": "Get Run Events",
        "description": "App-only tool: fetch incremental process timeline events for a Codex run.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "since_seq": {"type": "integer", "default": 0},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "list_runs",
        "title": "List Codex Runs",
        "description": "App-only tool: list recent and active Codex runs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "limit": {"type": "integer", "default": 25},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "cancel_run",
        "title": "Cancel Codex Run",
        "description": "App-only tool: terminate an active Codex run.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


class McpServer:
    """Minimal JSON-RPC 2.0 stdio MCP server."""

    def __init__(self, manager: RunManager) -> None:
        self.manager = manager

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if req_id is None:
            return None

        try:
            if method == "initialize":
                proto = str(params.get("protocolVersion") or "2025-03-26")
                result = {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": "codex-in-anti", "version": "0.3.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS_DEF}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                result = self._call_tool(name, arguments)
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "Codex Worker UI",
                            "description": "Live Codex-style process timeline viewer",
                            "mimeType": "text/html;profile=mcp-app",
                        }
                    ]
                }
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_URI:
                    return self._error(req_id, -32602, f"Unknown resource URI: {uri}")
                result = {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": load_app_html(),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                }
            else:
                return self._error(req_id, -32601, f"Method not found: {method}")

            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return self._error(req_id, -32603, str(exc))

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "start_codex_task":
            state = self.manager.start_run(args)
            summary = state.to_summary_dict()
            structured = {
                "view": "run",
                **summary,
            }
            text = (
                f"Started Codex task run_id={state.run_id} (mode={state.mode}, "
                f"config_mode={state.config_mode}, persist={state.persist}, cwd={state.cwd}). "
                f"Call wait_codex_task(run_id={state.run_id!r}) to await completion in safe <=120s slices, "
                f"or probe_codex_task(run_id={state.run_id!r}) to inspect live progress and scope drift."
            )
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": structured,
                "isError": False,
            }

        if name == "wait_codex_task":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                raise ValueError("'run_id' is required.")
            raw_timeout = args.get("timeout")
            requested_wait = (
                int(raw_timeout)
                if raw_timeout is not None and int(raw_timeout) > 0
                else DEFAULT_WAIT_SLICE_SEC
            )
            effective_wait = max(1, min(MAX_MCP_WAIT_SLICE_SEC, requested_wait))
            summary, running_probe = self.manager.wait_run(run_id, wait_slice_sec=effective_wait)

            # 协议核心：后台仍在正常运行时返回 isError=False 与紧凑脉搏摘要，彻底杜绝假报错刷屏
            if running_probe is not None and summary.get("status") == "running":
                pulse_text = format_running_pulse_text(running_probe, effective_wait)
                return {
                    "content": [{"type": "text", "text": pulse_text}],
                    "structuredContent": running_probe,
                    "isError": False,
                }

            is_hard_error = summary.get("status") in ("error", "cancelled") or not bool(
                summary.get("ok")
            )
            return {
                "content": [
                    {"type": "text", "text": json.dumps(summary, ensure_ascii=False, indent=2)}
                ],
                "structuredContent": summary,
                "isError": is_hard_error,
            }

        if name == "probe_codex_task":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                raise ValueError("'run_id' is required.")
            raw_allowed = args.get("allowed_paths")
            allowed_paths = (
                [str(p) for p in raw_allowed if isinstance(p, str)]
                if isinstance(raw_allowed, list)
                else None
            )
            recent_steps = int(args.get("recent_steps") or 6)
            probe = self.manager.probe_run(
                run_id,
                recent_steps=recent_steps,
                allowed_paths=allowed_paths,
            )
            return {
                "content": [{"type": "text", "text": format_probe_report_text(probe)}],
                "structuredContent": probe,
                "isError": False,
            }

        if name == "stop_codex_task":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                raise ValueError("'run_id' is required.")
            reason = args.get("reason")
            reason_str = str(reason) if isinstance(reason, str) else None
            summary = self.manager.cancel_run(run_id, reason=reason_str)
            text = (
                f"Stopped Codex task run_id={run_id}: {summary.get('error') or 'Cancelled.'}"
            )
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": summary,
                "isError": False,
            }

        if name == "open_codex_panel":
            runs = self.manager.list_runs(limit=25)
            requested_id = args.get("run_id")
            selected_run_id = (
                str(requested_id)
                if isinstance(requested_id, str) and requested_id
                else (runs[0]["run_id"] if runs else None)
            )
            payload = {
                "view": "panel",
                "selected_run_id": selected_run_id,
                "runs": runs,
            }
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Codex Worker panel ready ({len(runs)} recent runs).",
                    }
                ],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "get_run_events":
            run_id = str(args.get("run_id") or "").strip()
            since_seq = int(args.get("since_seq") or 0)
            data = self.manager.get_run_events(run_id, since_seq=since_seq)
            return {
                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                "structuredContent": data,
                "isError": False,
            }

        if name == "list_runs":
            limit = int(args.get("limit") or 25)
            runs = self.manager.list_runs(limit=limit)
            payload = {"runs": runs}
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "structuredContent": payload,
                "isError": False,
            }

        if name == "cancel_run":
            run_id = str(args.get("run_id") or "").strip()
            summary = self.manager.cancel_run(run_id)
            return {
                "content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}],
                "structuredContent": summary,
                "isError": False,
            }

        raise ValueError(f"Unknown tool: {name}")

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def main() -> int:
    parser = argparse.ArgumentParser(description="Codex Worker MCP App Server")
    parser.add_argument(
        "--data-dir",
        default=str(Path.home() / ".codex" / "codex-in-anti-data"),
        help="Persistent directory for run state and logs.",
    )
    args = parser.parse_args()
    manager = RunManager(Path(args.data_dir).expanduser())
    server = McpServer(manager)

    write_lock = threading.Lock()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err = McpServer._error(None, -32700, f"Parse error: {exc}")
            with write_lock:
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            continue

        resp = server.handle_request(req)
        if resp is not None:
            with write_lock:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
