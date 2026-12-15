# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0

"""CLI harness adapters for agy, claude, codex, and offline mock testing."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import IO, Any

logger = logging.getLogger("warroom.harnesses")


@dataclass
class HarnessResult:
    ok: bool
    reply_text: str
    session_id: str | None
    raw_stderr: str = ""
    error: str | None = None
    returncode: int = 0


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def _now_hms() -> str:
    return dt.datetime.now().strftime("%H:%M:%S")


def terminate_process_tree(proc: subprocess.Popen[str], sig: int = signal.SIGKILL) -> None:
    """Terminate `proc` and its POSIX process group when running in a dedicated session."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1 and os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, sig)
            return
    with contextlib.suppress(OSError):
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()


def _reap_process(proc: subprocess.Popen[str]) -> None:
    """Close pipes and reap `proc` so timed-out or interrupted turns never leak zombies."""
    for stream_attr in ("stdin", "stdout", "stderr"):
        pipe = getattr(proc, stream_attr, None)
        if pipe is not None:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        terminate_process_tree(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2)
    except OSError:
        pass


def update_live_seat(
    room_dir: str,
    actor: str | None,
    patch: dict[str, Any],
    append_step: dict[str, str] | None = None,
) -> None:
    """Atomically update `<room_dir>/live_status.json` for real-time SSE Web UI telemetry."""
    if not room_dir or not actor or not os.path.isdir(room_dir):
        return
    lock_path = os.path.join(room_dir, "live.lock")
    live_path = os.path.join(room_dir, "live_status.json")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data: dict[str, Any] = {"seats": {}, "updated_at": _now_iso()}
            if os.path.exists(live_path):
                try:
                    with open(live_path, encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, json.JSONDecodeError) as exc:
                    logger.debug("Resetting unreadable live_status.json in %s: %s", room_dir, exc)
            seats = data.setdefault("seats", {})
            cur = seats.get(actor, {})
            if patch.get("reset_steps"):
                cur["recent_steps"] = []
            for k, v in patch.items():
                if k != "reset_steps":
                    cur[k] = v
            if append_step:
                steps: list[dict[str, str]] = cur.setdefault("recent_steps", [])
                if not steps or steps[-1].get("summary") != append_step.get("summary"):
                    steps.append({"ts": _now_hms(), **append_step})
                    if len(steps) > 12:
                        cur["recent_steps"] = steps[-12:]
            cur["updated_at"] = _now_iso()
            seats[actor] = cur
            data["updated_at"] = _now_iso()
            tmp = f"{live_path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, live_path)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    except OSError as exc:
        logger.debug("Skipped live_status update for %s in %s: %s", actor, room_dir, exc)


def _find_bin(name: str, fallbacks: list[str]) -> str:
    found = shutil.which(name)
    if found:
        return found
    for fb in fallbacks:
        exp = os.path.expanduser(fb)
        if os.path.isfile(exp) and os.access(exp, os.X_OK):
            return exp
    raise FileNotFoundError(f"Executable '{name}' not found in PATH or standard locations.")


def _detect_codex_default_model() -> str:
    """Read configured default model from `$CODEX_HOME/config.toml` or `~/.codex/config.toml`."""
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    cfg = os.path.join(codex_home, "config.toml")
    if os.path.isfile(cfg):
        try:
            with open(cfg, encoding="utf-8", errors="ignore") as f:
                for raw in f:
                    line = raw.strip()
                    if line.startswith("["):
                        break
                    if line.startswith("model") and "=" in line:
                        key, val = line.split("=", 1)
                        if key.strip() == "model":
                            cleaned = val.split("#", 1)[0].strip().strip('"').strip("'")
                            if cleaned:
                                return cleaned
        except OSError:
            pass
    return "codex"


def _drain_stderr(pipe: IO[str], sink: list[str]) -> None:
    try:
        for line in iter(pipe.readline, ""):
            sink.append(line)
    except (OSError, ValueError):
        return


def run_claude_turn(
    prompt: str,
    cwd: str,
    room_dir: str,
    role: str,
    session_id: str | None = None,
    model: str | None = None,
    timeout_sec: int = 600,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    """Invoke `claude -p --verbose --output-format stream-json` with live telemetry."""
    bin_path = _find_bin("claude", ["/opt/homebrew/bin/claude", "~/.local/bin/claude"])
    actor = (env_extra or {}).get("WARROOM_ACTOR")
    active_sid = session_id or str(uuid.uuid4())
    cmd: list[str] = [bin_path, "-p", "--verbose", "--output-format", "stream-json"]

    if session_id:
        cmd.extend(["--resume", session_id])
    else:
        cmd.extend(["--session-id", active_sid])

    if model:
        cmd.extend(["--model", model])

    if role == "reviewer":
        cmd.extend([
            "--permission-mode",
            "dontAsk",
            "--permission-prompts",
            "none",
            "--disallowedTools",
            "Edit,Write,NotebookEdit",
            "--add-dir",
            cwd,
        ])
    else:
        cmd.extend([
            "--permission-mode",
            "bypassPermissions",
            "--add-dir",
            cwd,
            "--add-dir",
            room_dir,
        ])

    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=env,
        bufsize=1,
        start_new_session=True,
    )
    update_live_seat(
        room_dir,
        actor,
        {
            "state": "running",
            "harness": "claude",
            "role": role,
            "pid": proc.pid,
            "model": model or "claude",
            "started_at": _now_iso(),
            "activity": "Initializing Claude session…",
            "preview": "",
            "reset_steps": True,
        },
    )

    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    with contextlib.suppress(BrokenPipeError, OSError):
        proc.stdin.write(prompt)
        proc.stdin.close()

    stderr_lines: list[str] = []
    err_thread = threading.Thread(
        target=_drain_stderr, args=(proc.stderr, stderr_lines), daemon=True
    )
    err_thread.start()

    timed_out = False
    timer = threading.Timer(timeout_sec, terminate_process_tree, args=(proc,))
    timer.start()

    parsed_sid = active_sid
    detected_model = model or "claude"
    reply_text = ""
    assistant_texts: list[str] = []
    is_error = False

    try:
        for raw_line in iter(proc.stdout.readline, ""):
            if time.monotonic() - t0 > timeout_sec:
                timed_out = True
                terminate_process_tree(proc)
                break
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(evt, dict):
                continue

            sid_cand = evt.get("session_id")
            if sid_cand:
                parsed_sid = str(sid_cand)

            etype = evt.get("type")
            if etype == "system" and evt.get("subtype") == "init":
                detected_model = str(evt.get("model") or detected_model)
                update_live_seat(
                    room_dir,
                    actor,
                    {
                        "model": detected_model,
                        "activity": f"Connected ({detected_model}), analyzing context…",
                    },
                )
            elif etype == "assistant":
                msg = evt.get("message") or {}
                if msg.get("model"):
                    detected_model = str(msg["model"])
                for block in msg.get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking":
                        thought = (block.get("thinking") or "").strip().replace("\n", " ")
                        if thought:
                            update_live_seat(
                                room_dir,
                                actor,
                                {"activity": "Reasoning…", "preview": thought[:180]},
                            )
                    elif btype == "tool_use":
                        tname = block.get("name", "Tool")
                        tinp = block.get("input") or {}
                        target = (
                            tinp.get("file_path")
                            or tinp.get("path")
                            or tinp.get("pattern")
                            or tinp.get("command")
                            or ""
                        )
                        if isinstance(target, str) and len(target) > 72:
                            target = target[:72] + "…"
                        summary = f"Tool {tname}" + (f": {target}" if target else "")
                        update_live_seat(
                            room_dir,
                            actor,
                            {"activity": summary},
                            append_step={"kind": "tool", "summary": summary},
                        )
                    elif btype == "text":
                        txt = (block.get("text") or "").strip()
                        if txt:
                            assistant_texts.append(txt)
                            update_live_seat(
                                room_dir,
                                actor,
                                {
                                    "activity": "Drafting response & ticket ops…",
                                    "preview": txt[:200],
                                },
                            )
            elif etype == "result":
                if evt.get("result") is not None:
                    reply_text = str(evt["result"])
                if evt.get("is_error"):
                    is_error = True
    except (OSError, ValueError) as exc:
        terminate_process_tree(proc)
        update_live_seat(
            room_dir, actor, {"state": "error", "pid": None, "activity": f"Interrupted: {exc}"}
        )
        return HarnessResult(
            ok=False, reply_text="", session_id=parsed_sid, error=str(exc), returncode=1
        )
    finally:
        timer.cancel()
        _reap_process(proc)
        err_thread.join(timeout=2)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    stderr = "".join(stderr_lines).strip()
    if not reply_text and assistant_texts:
        reply_text = "\n\n".join(assistant_texts)

    if timed_out or (elapsed_ms >= timeout_sec * 1000 and proc.returncode != 0):
        update_live_seat(
            room_dir,
            actor,
            {
                "state": "error",
                "pid": None,
                "activity": f"Timed out ({timeout_sec}s)",
                "last_duration_ms": elapsed_ms,
            },
        )
        return HarnessResult(
            ok=False,
            reply_text="",
            session_id=parsed_sid,
            raw_stderr=stderr,
            error=f"claude timed out after {timeout_sec}s",
            returncode=124,
        )

    ok = (proc.returncode == 0) and not is_error
    update_live_seat(
        room_dir,
        actor,
        {
            "state": "idle" if ok else "error",
            "pid": None,
            "model": detected_model,
            "activity": f"Completed ({elapsed_ms / 1000:.1f}s)"
            if ok
            else f"Failed (code {proc.returncode})",
            "last_duration_ms": elapsed_ms,
        },
    )

    if not ok and not reply_text:
        return HarnessResult(
            ok=False,
            reply_text="",
            session_id=parsed_sid,
            raw_stderr=stderr,
            error=stderr or f"claude exited with code {proc.returncode}",
            returncode=proc.returncode or 1,
        )

    return HarnessResult(
        ok=ok,
        reply_text=reply_text.strip(),
        session_id=parsed_sid,
        raw_stderr=stderr,
        error=None if ok else (reply_text or stderr or f"exit {proc.returncode}"),
        returncode=proc.returncode or (1 if is_error else 0),
    )


def run_codex_turn(
    prompt: str,
    cwd: str,
    room_dir: str,
    role: str,
    session_id: str | None = None,
    model: str | None = None,
    timeout_sec: int = 600,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    """Invoke `codex exec` or `codex exec resume` with live NDJSON telemetry."""
    bin_path = _find_bin("codex", ["/opt/homebrew/bin/codex", "/usr/local/bin/codex"])
    actor = (env_extra or {}).get("WARROOM_ACTOR")

    fd, last_msg_path = tempfile.mkstemp(prefix="warroom_codex_msg_", suffix=".txt")
    os.close(fd)

    try:
        if session_id is None:
            cmd: list[str] = [
                bin_path,
                "exec",
                "--skip-git-repo-check",
                "-C",
                cwd,
                "--json",
                "-o",
                last_msg_path,
            ]
            if model:
                cmd.extend(["-m", model])
            if role == "reviewer":
                cmd.extend(["-s", "read-only", "-c", 'approval_policy="never"'])
            else:
                cmd.extend([
                    "-s",
                    "workspace-write",
                    "--add-dir",
                    room_dir,
                    "-c",
                    'approval_policy="never"',
                ])
            cmd.append("-")
        else:
            cmd = [
                bin_path,
                "exec",
                "resume",
                "--skip-git-repo-check",
                "--json",
                "-o",
                last_msg_path,
            ]
            if model:
                cmd.extend(["-m", model])
            if role == "reviewer":
                cmd.extend(["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"'])
            else:
                cmd.extend([
                    "-c",
                    'sandbox_mode="workspace-write"',
                    "-c",
                    'approval_policy="never"',
                ])
            cmd.extend([session_id, "-"])

        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)

        t0 = time.monotonic()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=env,
            bufsize=1,
            start_new_session=True,
        )
        disp_model = model or _detect_codex_default_model()
        update_live_seat(
            room_dir,
            actor,
            {
                "state": "running",
                "harness": "codex",
                "role": role,
                "pid": proc.pid,
                "model": disp_model,
                "started_at": _now_iso(),
                "activity": f"Starting Codex ({disp_model})…",
                "preview": "",
                "reset_steps": True,
            },
        )

        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        with contextlib.suppress(BrokenPipeError, OSError):
            proc.stdin.write(prompt)
            proc.stdin.close()

        stderr_lines: list[str] = []
        err_thread = threading.Thread(
            target=_drain_stderr, args=(proc.stderr, stderr_lines), daemon=True
        )
        err_thread.start()

        timed_out = False
        timer = threading.Timer(timeout_sec, terminate_process_tree, args=(proc,))
        timer.start()

        parsed_sid = session_id
        fallback_agent_msgs: list[str] = []

        try:
            for raw_line in iter(proc.stdout.readline, ""):
                if time.monotonic() - t0 > timeout_sec:
                    timed_out = True
                    terminate_process_tree(proc)
                    break
                line = raw_line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(evt, dict):
                    continue

                tid = evt.get("thread_id") or evt.get("session_id") or evt.get("conversation_id")
                if tid and not parsed_sid:
                    parsed_sid = str(tid)

                etype = evt.get("type", "")
                item = evt.get("item")
                if etype == "turn.started":
                    update_live_seat(
                        room_dir, actor, {"activity": "Reasoning & inspecting workspace…"}
                    )
                elif isinstance(item, dict):
                    itype = item.get("type", "")
                    if itype == "reasoning":
                        rtxt = (item.get("text") or "").strip().replace("\n", " ")
                        if rtxt:
                            update_live_seat(
                                room_dir,
                                actor,
                                {"activity": "Reasoning…", "preview": rtxt[:180]},
                            )
                    elif itype == "command_execution":
                        cmd_str = str(item.get("command") or "").strip()
                        if len(cmd_str) > 76:
                            cmd_str = cmd_str[:76] + "…"
                        phase = "Running" if "started" in etype else "Finished"
                        summary = f"{phase}: {cmd_str}" if cmd_str else phase
                        update_live_seat(
                            room_dir,
                            actor,
                            {"activity": summary},
                            append_step={"kind": "cmd", "summary": summary},
                        )
                    elif itype in ("file_change", "patch_apply"):
                        summary = f"Edited: {item.get('path') or item.get('files') or ''}"
                        update_live_seat(
                            room_dir,
                            actor,
                            {"activity": summary},
                            append_step={"kind": "edit", "summary": summary[:84]},
                        )
                    elif itype in ("agent_message", "message"):
                        txt = item.get("text")
                        if isinstance(txt, str) and txt.strip():
                            fallback_agent_msgs.append(txt.strip())
                            update_live_seat(
                                room_dir,
                                actor,
                                {
                                    "activity": "Finalizing response & ticket ops…",
                                    "preview": txt.strip()[:200],
                                },
                            )
        finally:
            timer.cancel()
            _reap_process(proc)
            err_thread.join(timeout=2)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        stderr = "".join(stderr_lines).strip()

        if timed_out or (elapsed_ms >= timeout_sec * 1000 and proc.returncode != 0):
            update_live_seat(
                room_dir,
                actor,
                {
                    "state": "error",
                    "pid": None,
                    "activity": f"Timed out ({timeout_sec}s)",
                    "last_duration_ms": elapsed_ms,
                },
            )
            return HarnessResult(
                ok=False,
                reply_text="",
                session_id=parsed_sid,
                raw_stderr=stderr,
                error=f"codex timed out after {timeout_sec}s",
                returncode=124,
            )

        reply_text = ""
        if os.path.exists(last_msg_path):
            with open(last_msg_path, encoding="utf-8", errors="replace") as f:
                reply_text = f.read().strip()
        if not reply_text and fallback_agent_msgs:
            reply_text = fallback_agent_msgs[-1]

        ok = proc.returncode == 0
        update_live_seat(
            room_dir,
            actor,
            {
                "state": "idle" if ok else "error",
                "pid": None,
                "activity": f"Completed ({elapsed_ms / 1000:.1f}s)"
                if ok
                else f"Failed (code {proc.returncode})",
                "last_duration_ms": elapsed_ms,
            },
        )

        if not ok and not reply_text:
            return HarnessResult(
                ok=False,
                reply_text="",
                session_id=parsed_sid,
                raw_stderr=stderr,
                error=stderr or f"codex exited with code {proc.returncode}",
                returncode=proc.returncode or 1,
            )

        return HarnessResult(
            ok=ok,
            reply_text=reply_text,
            session_id=parsed_sid,
            raw_stderr=stderr,
            error=None if ok else (stderr or f"exit {proc.returncode}"),
            returncode=proc.returncode or 0,
        )
    finally:
        with contextlib.suppress(OSError):
            os.remove(last_msg_path)


def run_agy_turn(
    prompt: str,
    cwd: str,
    room_dir: str,
    role: str,
    session_id: str | None = None,
    model: str | None = None,
    timeout_sec: int = 600,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    """Invoke `agy -p` with conversation continuity and live status tracking."""
    bin_path = _find_bin("agy", ["~/.local/bin/agy", "/opt/homebrew/bin/agy"])
    actor = (env_extra or {}).get("WARROOM_ACTOR")
    cmd: list[str] = [bin_path, "-p", "--output-format", "json", "--add-dir", cwd]

    if session_id:
        cmd.extend(["--conversation", session_id])
    if model:
        cmd.extend(["--model", model])

    if role == "reviewer":
        cmd.extend(["--mode", "plan"])
    else:
        cmd.extend([
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--add-dir",
            room_dir,
        ])

    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    t0 = time.monotonic()
    update_live_seat(
        room_dir,
        actor,
        {
            "state": "running",
            "harness": "agy",
            "role": role,
            "model": model or "agy",
            "started_at": _now_iso(),
            "activity": "Running Antigravity CLI turn…",
            "preview": "",
            "reset_steps": True,
        },
    )
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        update_live_seat(
            room_dir,
            actor,
            {"state": "error", "pid": None, "activity": f"Timed out ({timeout_sec}s)"},
        )
        return HarnessResult(
            ok=False,
            reply_text="",
            session_id=session_id,
            error=f"agy timed out after {timeout_sec}s",
            returncode=124,
        )

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    parsed_sid = session_id
    reply_text = stdout

    if stdout:
        for candidate in [stdout, stdout.splitlines()[-1]]:
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed_sid = (
                        obj.get("conversation_id")
                        or obj.get("conversationId")
                        or obj.get("session_id")
                        or parsed_sid
                    )
                    for key in ("result", "response", "text", "output", "message"):
                        if isinstance(obj.get(key), str):
                            reply_text = obj[key]
                            break
                    break
            except json.JSONDecodeError:
                continue

    ok = proc.returncode == 0
    update_live_seat(
        room_dir,
        actor,
        {
            "state": "idle" if ok else "error",
            "pid": None,
            "activity": f"Completed ({elapsed_ms / 1000:.1f}s)"
            if ok
            else f"Failed (code {proc.returncode})",
            "last_duration_ms": elapsed_ms,
        },
    )

    if not ok and not reply_text:
        return HarnessResult(
            ok=False,
            reply_text="",
            session_id=parsed_sid,
            raw_stderr=stderr,
            error=stderr or f"agy exited with code {proc.returncode}",
            returncode=proc.returncode,
        )

    return HarnessResult(
        ok=ok,
        reply_text=reply_text.strip(),
        session_id=parsed_sid,
        raw_stderr=stderr,
        error=None if ok else (stderr or f"exit {proc.returncode}"),
        returncode=proc.returncode,
    )


def run_mock_turn(
    prompt: str,
    cwd: str,
    room_dir: str,
    role: str,
    session_id: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    """Deterministic offline test harness driven by `<room_dir>/mock_scripts.json`."""
    del prompt, role
    sid = session_id or f"mock-{uuid.uuid4().hex[:8]}"
    actor = (env_extra or {}).get("WARROOM_ACTOR", "mock")
    update_live_seat(
        room_dir, actor, {"state": "running", "harness": "mock", "activity": "Running mock turn…"}
    )
    script_file = os.path.join(room_dir, "mock_scripts.json")
    reply = "[[NO_REPLY]]"
    if os.path.exists(script_file):
        with open(script_file, encoding="utf-8") as f:
            scripts = json.load(f)
        queue = scripts.get(actor, [])
        if queue:
            step = queue.pop(0)
            with open(script_file, "w", encoding="utf-8") as f:
                json.dump(scripts, f, ensure_ascii=False, indent=2)
            if isinstance(step, dict) and step.get("cmd"):
                cmd_arg = step["cmd"]
                cmd_list = cmd_arg if isinstance(cmd_arg, list) else ["/bin/sh", "-c", str(cmd_arg)]
                subprocess.run(
                    cmd_list,
                    cwd=cwd,
                    env={**os.environ, **(env_extra or {})},
                    check=True,
                )
                reply = step.get("reply", "[[NO_REPLY]]")
            else:
                reply = str(step)
    update_live_seat(
        room_dir, actor, {"state": "idle", "pid": None, "activity": "Mock turn completed"}
    )
    return HarnessResult(ok=True, reply_text=reply, session_id=sid)


def invoke_seat_harness(
    harness: str,
    prompt: str,
    cwd: str,
    room_dir: str,
    role: str,
    session_id: str | None = None,
    model: str | None = None,
    timeout_sec: int = 600,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    if harness == "claude":
        return run_claude_turn(
            prompt, cwd, room_dir, role, session_id, model, timeout_sec, env_extra
        )
    if harness == "codex":
        return run_codex_turn(
            prompt, cwd, room_dir, role, session_id, model, timeout_sec, env_extra
        )
    if harness == "agy":
        return run_agy_turn(prompt, cwd, room_dir, role, session_id, model, timeout_sec, env_extra)
    if harness == "mock":
        return run_mock_turn(prompt, cwd, room_dir, role, session_id, env_extra)
    raise ValueError(f"Unsupported CLI harness: {harness}")
