#!/usr/bin/env python3
# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0

"""Local real-time SSE Web dashboard server for Agent War Room."""

from __future__ import annotations

import contextlib
import fcntl
import http.server
import json
import logging
import os
import signal
import socketserver
import sys
import threading
import time
import urllib.parse
import webbrowser
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import roomctl
from board_render import compute_active_locks

logger = logging.getLogger("warroom.server")

REGISTRY_DIR = os.path.expanduser("~/.warroom")
REGISTRY_FILE = os.environ.get("WARROOM_REGISTRY_FILE") or os.path.join(
    REGISTRY_DIR, "registry.json"
)
MAX_JSON_BODY_BYTES = 2 * 1024 * 1024

_LOOP_GUARD = threading.Lock()
_ACTIVE_LOOPS: set[str] = set()

HANDLER_ERRORS = (
    FileNotFoundError,
    KeyError,
    OSError,
    PermissionError,
    RuntimeError,
    ValueError,
    json.JSONDecodeError,
)


def register_room_dir(room: dict[str, Any], room_dir: str) -> None:
    """Persist room metadata into `~/.warroom/registry.json` for multi-room Web discovery."""
    if os.environ.get("WARROOM_SKIP_REGISTRY") == "1":
        return
    try:
        os.makedirs(REGISTRY_DIR, exist_ok=True)
        lock_file = os.path.join(REGISTRY_DIR, "registry.lock")
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            entries: list[dict[str, Any]] = []
            if os.path.exists(REGISTRY_FILE):
                try:
                    with open(REGISTRY_FILE, encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, list):
                        entries = loaded
                except (OSError, json.JSONDecodeError):
                    entries = []

            real_dir = os.path.realpath(room_dir)
            record = {
                "room_id": room.get("room_id"),
                "title": room.get("title") or room.get("room_id"),
                "room_dir": real_dir,
                "workspace": room.get("workspace"),
                "leader": room.get("leader"),
                "updated_at": room.get("updated_at") or roomctl.now_iso(),
            }
            entries = [e for e in entries if os.path.realpath(e.get("room_dir", "")) != real_dir]
            entries.insert(0, record)
            entries = entries[:60]

            tmp = f"{REGISTRY_FILE}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(entries, f, ensure_ascii=False, indent=2)
            os.replace(tmp, REGISTRY_FILE)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
    except OSError as exc:
        logger.debug("Failed to update room registry %s: %s", REGISTRY_FILE, exc)


def discover_rooms(extra_dirs: list[str] | None = None) -> list[dict[str, Any]]:
    """Return valid room summaries ordered by `updated_at` descending."""
    candidate_dirs: list[str] = []
    seen: set[str] = set()

    for d in extra_dirs or []:
        if not d:
            continue
        exp = os.path.realpath(os.path.expanduser(d))
        if os.path.isfile(os.path.join(exp, "room.json")) and exp not in seen:
            seen.add(exp)
            candidate_dirs.append(exp)
        elif os.path.isdir(exp):
            wr = os.path.join(exp, ".warroom")
            for sub_root in (exp, wr):
                if os.path.isdir(sub_root):
                    try:
                        children = os.listdir(sub_root)
                    except OSError:
                        continue
                    for child in children:
                        cp = os.path.realpath(os.path.join(sub_root, child))
                        if os.path.isfile(os.path.join(cp, "room.json")) and cp not in seen:
                            seen.add(cp)
                            candidate_dirs.append(cp)

    if os.path.exists(REGISTRY_FILE):
        try:
            with open(REGISTRY_FILE, encoding="utf-8") as f:
                reg = json.load(f)
            if isinstance(reg, list):
                for item in reg:
                    rd = item.get("room_dir") if isinstance(item, dict) else None
                    if rd:
                        rp = os.path.realpath(rd)
                        if os.path.isfile(os.path.join(rp, "room.json")) and rp not in seen:
                            seen.add(rp)
                            candidate_dirs.append(rp)
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("Ignoring unreadable registry %s: %s", REGISTRY_FILE, exc)

    summaries: list[dict[str, Any]] = []
    for rdir in candidate_dirs:
        try:
            room, issues, messages = roomctl.load_state(rdir)
        except (OSError, json.JSONDecodeError, KeyError):
            continue
        live = _read_live_status(rdir)
        counts = {"OPEN": 0, "REOPENED": 0, "CLAIMED": 0, "IN_REVIEW": 0, "CLOSED": 0, "WONTFIX": 0}
        for iss in issues:
            st = iss.get("status", "OPEN")
            counts[st] = counts.get(st, 0) + 1
        running_seats = [
            h
            for h, info in (live.get("seats") or {}).items()
            if isinstance(info, dict) and info.get("state") == "running"
        ]
        with _LOOP_GUARD:
            loop_active = rdir in _ACTIVE_LOOPS
        summaries.append({
            "room_id": room.get("room_id"),
            "title": room.get("title") or room.get("room_id"),
            "goal": room.get("goal", ""),
            "room_dir": rdir,
            "workspace": room.get("workspace"),
            "leader": room.get("leader"),
            "isolation_mode": room.get("isolation_mode", "file-lock"),
            "updated_at": room.get("updated_at", ""),
            "total_issues": len(issues),
            "issue_counts": counts,
            "total_messages": len(messages),
            "running_seats": running_seats,
            "loop_active": loop_active,
            "relay_paused": bool(room.get("relay_paused")),
        })

    summaries.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return summaries


def _read_live_status(room_dir: str) -> dict[str, Any]:
    live_path = os.path.join(room_dir, "live_status.json")
    if not os.path.exists(live_path):
        return {"seats": {}}
    try:
        with open(live_path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"seats": {}}
    except (OSError, json.JSONDecodeError):
        return {"seats": {}}


def resolve_room_dir(room_query: str | None, extra_dirs: list[str]) -> str:
    rooms = discover_rooms(extra_dirs)
    if not room_query:
        if not rooms:
            raise FileNotFoundError("No War Rooms registered yet. Run `roomctl.py init` first.")
        return rooms[0]["room_dir"]

    exp = os.path.realpath(os.path.expanduser(room_query))
    if os.path.isfile(os.path.join(exp, "room.json")):
        return exp
    for r in rooms:
        if r["room_id"] == room_query or r["room_dir"] == exp:
            return r["room_dir"]
    raise FileNotFoundError(f"War Room '{room_query}' not found.")


def build_full_snapshot(room_dir: str) -> dict[str, Any]:
    with roomctl.room_flock(room_dir):
        room, issues, messages = roomctl.load_state(room_dir)
    live = _read_live_status(room_dir)
    with _LOOP_GUARD:
        loop_active = os.path.realpath(room_dir) in _ACTIVE_LOOPS
    return {
        "room": room,
        "room_dir": os.path.realpath(room_dir),
        "issues": issues,
        "messages": messages,
        "locks": compute_active_locks(issues),
        "live": live,
        "loop_active": loop_active,
        "server_ts": roomctl.now_iso(),
    }


def _room_fingerprint(room_dir: str) -> tuple[Any, ...]:
    mtimes: list[float] = []
    for fname in ("room.json", "issues.json", "messages.jsonl", "live_status.json"):
        fpath = os.path.join(room_dir, fname)
        try:
            mtimes.append(os.path.getmtime(fpath))
        except OSError:
            mtimes.append(0.0)
    with _LOOP_GUARD:
        active = os.path.realpath(room_dir) in _ACTIVE_LOOPS
    return (*mtimes, active)


def _terminate_active_seat_processes(room_dir: str) -> list[int]:
    """Signal active harness process groups only when verified by a live per-seat flock."""
    killed_pids: list[int] = []
    live = _read_live_status(room_dir)
    for handle, info in (live.get("seats") or {}).items():
        if not isinstance(info, dict) or info.get("state") != "running":
            continue
        pid = info.get("pid")
        if not isinstance(pid, int) or pid <= 1:
            continue
        if not roomctl.is_seat_lock_held(room_dir, handle):
            continue
        signaled = False
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pid, signal.SIGTERM)
                signaled = True
        if not signaled:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGTERM)
                signaled = True
        if signaled:
            killed_pids.append(pid)
    return killed_pids


def start_background_loop(room_dir: str, max_hops: int | None = None) -> bool:
    real_dir = os.path.realpath(room_dir)
    with _LOOP_GUARD:
        if real_dir in _ACTIVE_LOOPS:
            return False
        _ACTIVE_LOOPS.add(real_dir)

    def _runner() -> None:
        try:
            with roomctl.room_flock(real_dir):
                room, issues, messages = roomctl.load_state(real_dir)
                if room.get("relay_paused"):
                    room["relay_paused"] = False
                    roomctl.save_state(real_dir, room, issues, messages)
            roomctl.run_room_loop(real_dir, max_hops=max_hops, parallel=True)
        except HANDLER_ERRORS as exc:
            logger.warning("Background room loop failed for %s: %s", real_dir, exc)
            with (
                contextlib.suppress(OSError, json.JSONDecodeError),
                roomctl.room_flock(real_dir),
            ):
                room, issues, messages = roomctl.load_state(real_dir)
                new_msgs: list[dict[str, Any]] = []
                roomctl._append_msg_in_mem(
                    room,
                    messages,
                    new_msgs,
                    "system",
                    "system",
                    f"[SERVER LOOP ERROR] {exc}",
                    kind="system",
                )
                roomctl.save_state(real_dir, room, issues, messages, new_msgs)
        finally:
            with _LOOP_GUARD:
                _ACTIVE_LOOPS.discard(real_dir)

    t = threading.Thread(
        target=_runner, name=f"warroom-loop-{os.path.basename(real_dir)}", daemon=True
    )
    t.start()
    return True


class PayloadTooLargeError(ValueError):
    """Raised when an HTTP JSON request body exceeds `MAX_JSON_BODY_BYTES`."""


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(extra_dirs: list[str]) -> type[http.server.BaseHTTPRequestHandler]:
    ui_html_path = os.path.join(SCRIPT_DIR, "web_ui.html")

    class WarRoomHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug(fmt, *args)

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            parsed = urllib.parse.urlparse(origin)
            return parsed.hostname in ("127.0.0.1", "localhost", "::1")

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length") or "0"
            length = int(raw_len)
            if length <= 0:
                return {}
            if length > MAX_JSON_BODY_BYTES:
                raise PayloadTooLargeError("Request payload exceeds maximum body size limit.")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object.")
            return parsed

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if parsed.path in ("/", "/index.html"):
                    with open(ui_html_path, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(content)
                    return

                if parsed.path == "/api/rooms":
                    self._send_json(200, {"ok": True, "rooms": discover_rooms(extra_dirs)})
                    return

                if parsed.path == "/api/room":
                    rq = (qs.get("room") or [None])[0]
                    rdir = resolve_room_dir(rq, extra_dirs)
                    self._send_json(200, {"ok": True, **build_full_snapshot(rdir)})
                    return

                if parsed.path == "/api/file":
                    rq = (qs.get("room") or [None])[0]
                    rel_path = (qs.get("path") or [""])[0].strip()
                    rdir = resolve_room_dir(rq, extra_dirs)
                    with roomctl.room_flock(rdir):
                        room, _, _ = roomctl.load_state(rdir)
                    ws_real = os.path.realpath(room["workspace"])
                    target = os.path.realpath(os.path.join(ws_real, rel_path))
                    if not (target == ws_real or target.startswith(ws_real + os.sep)):
                        self._send_json(
                            403, {"ok": False, "error": "Path outside workspace is forbidden."}
                        )
                        return
                    if not os.path.isfile(target):
                        self._send_json(404, {"ok": False, "error": f"File not found: {rel_path}"})
                        return
                    size = os.path.getsize(target)
                    max_bytes = 128 * 1024
                    with open(target, "rb") as f:
                        raw_bytes = f.read(max_bytes)
                    if b"\x00" in raw_bytes[:2048]:
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "path": rel_path,
                                "binary": True,
                                "size": size,
                                "content": f"[Binary file ({size} bytes) — text preview unavailable]",
                            },
                        )
                        return
                    text_content = raw_bytes.decode("utf-8", errors="replace")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "path": rel_path,
                            "binary": False,
                            "size": size,
                            "truncated": size > max_bytes,
                            "content": text_content,
                        },
                    )
                    return

                if parsed.path == "/api/events":
                    rq = (qs.get("room") or [None])[0]
                    rdir = resolve_room_dir(rq, extra_dirs)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()

                    last_fp: tuple[Any, ...] | None = None
                    last_ping = time.monotonic()
                    try:
                        while True:
                            fp = _room_fingerprint(rdir)
                            if fp != last_fp:
                                last_fp = fp
                                snap = build_full_snapshot(rdir)
                                payload = json.dumps(snap, ensure_ascii=False)
                                chunk = f"event: snapshot\ndata: {payload}\n\n".encode()
                                self.wfile.write(chunk)
                                self.wfile.flush()
                                last_ping = time.monotonic()
                            elif time.monotonic() - last_ping >= 12.0:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                                last_ping = time.monotonic()
                            time.sleep(0.25)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

                self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {parsed.path}"})
            except FileNotFoundError as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
            except HANDLER_ERRORS as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:
            if not self._check_same_origin():
                self._send_json(403, {"ok": False, "error": "Cross-origin POST rejected."})
                return

            parsed = urllib.parse.urlparse(self.path)
            try:
                body = self._read_json_body()
                rq = body.get("room")
                rdir = resolve_room_dir(rq if isinstance(rq, str) else None, extra_dirs)

                if parsed.path == "/api/post":
                    text = str(body.get("message") or "").strip()
                    sender = str(body.get("as") or "human").strip().lstrip("@")
                    if not text:
                        self._send_json(400, {"ok": False, "error": "Message cannot be empty."})
                        return
                    with roomctl.room_flock(rdir):
                        room, issues, messages = roomctl.load_state(rdir)
                        new_msgs: list[dict[str, Any]] = []
                        role = (
                            "human"
                            if sender == "human"
                            else roomctl._require_seat_role(room, sender)
                        )
                        explicit = roomctl.parse_mentions(
                            text,
                            room["seats"],
                            sender=sender,
                            allow_all=(sender in ("human", room["leader"])),
                        )
                        hop = 0 if sender == "human" else int(room.get("current_hop", 0))
                        msg = roomctl._append_msg_in_mem(
                            room,
                            messages,
                            new_msgs,
                            sender=sender,
                            sender_role=role,
                            kind="chat",
                            text=text,
                            mentions=explicit,
                            hop=hop,
                        )
                        if sender in room["seats"]:
                            room["seats"][sender]["last_delivered_seq"] = msg["seq"]
                            room.get("pending_wakes", {}).pop(sender, None)
                        woken = roomctl._enqueue_wakes_for_message(
                            room,
                            sender=sender,
                            sender_role=role,
                            explicit_mentions=explicit,
                            msg_seq=msg["seq"],
                            hop=hop,
                            suppress_relay=roomctl.has_no_reply_directive(text),
                        )
                        roomctl.save_state(rdir, room, issues, messages, new_msgs)

                    loop_started = False
                    if body.get("auto_loop"):
                        loop_started = start_background_loop(rdir)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "seq": msg["seq"],
                            "woken": woken,
                            "loop_started": loop_started,
                        },
                    )
                    return

                if parsed.path == "/api/loop":
                    max_hops = body.get("max_hops")
                    started = start_background_loop(
                        rdir, max_hops=int(max_hops) if max_hops else None
                    )
                    self._send_json(200, {"ok": True, "started": started})
                    return

                if parsed.path == "/api/stop":
                    killed_pids = _terminate_active_seat_processes(rdir)
                    with roomctl.room_flock(rdir):
                        room, issues, messages = roomctl.load_state(rdir)
                        room["relay_paused"] = True
                        room["pending_wakes"] = {}
                        new_msgs = []
                        roomctl._append_msg_in_mem(
                            room,
                            messages,
                            new_msgs,
                            "system",
                            "system",
                            "[HUMAN PAUSE] Auto-relay paused from Web War Room"
                            + (f" (terminated PIDs: {killed_pids})" if killed_pids else ""),
                            kind="system",
                        )
                        roomctl.save_state(rdir, room, issues, messages, new_msgs)
                    self._send_json(200, {"ok": True, "killed_pids": killed_pids})
                    return

                if parsed.path == "/api/issue":
                    action = str(body.get("action") or "").strip().lower()
                    actor = str(body.get("as") or "human").strip().lstrip("@")
                    with roomctl.room_flock(rdir):
                        room, issues, messages = roomctl.load_state(rdir)
                        new_msgs = []
                        if action == "create":
                            iss = roomctl.op_issue_create(
                                room,
                                issues,
                                messages,
                                new_msgs,
                                actor=actor,
                                title=str(body.get("title") or ""),
                                severity=str(body.get("severity") or "P2"),
                                kind=str(body.get("kind") or "bug"),
                                files=body.get("files"),
                                description=str(body.get("description") or ""),
                            )
                        elif action == "close":
                            iss = roomctl.op_issue_close(
                                room,
                                issues,
                                messages,
                                new_msgs,
                                actor=actor,
                                issue_id=str(body.get("id") or ""),
                                note=str(
                                    body.get("note") or "Approved and closed via Web War Room"
                                ),
                                allow_self_close=True,
                            )
                        elif action == "reopen":
                            iss = roomctl.op_issue_reopen(
                                room,
                                issues,
                                messages,
                                new_msgs,
                                actor=actor,
                                issue_id=str(body.get("id") or ""),
                                reason=str(body.get("reason") or "Reopened via Web War Room"),
                            )
                            prev_owner = iss.get("assignee")
                            if (
                                prev_owner
                                and prev_owner != actor
                                and prev_owner in room.get("seats", {})
                            ):
                                roomctl._enqueue_wakes_for_message(
                                    room,
                                    sender=actor,
                                    sender_role=roomctl._require_seat_role(room, actor),
                                    explicit_mentions=[prev_owner],
                                    msg_seq=int(room["last_seq"]),
                                    hop=0 if actor == "human" else int(room.get("current_hop", 0)),
                                )
                        elif action == "wontfix":
                            iss = roomctl.op_issue_wontfix(
                                room,
                                issues,
                                messages,
                                new_msgs,
                                actor="human",
                                issue_id=str(body.get("id") or ""),
                                reason=str(
                                    body.get("reason") or "Marked Won't Fix via Web War Room"
                                ),
                            )
                        elif action == "comment":
                            iss = roomctl.op_issue_comment(
                                room,
                                issues,
                                messages,
                                new_msgs,
                                actor=actor,
                                issue_id=str(body.get("id") or ""),
                                text=str(body.get("text") or ""),
                            )
                        else:
                            self._send_json(
                                400, {"ok": False, "error": f"Unsupported issue action '{action}'"}
                            )
                            return
                        roomctl.save_state(rdir, room, issues, messages, new_msgs)
                    self._send_json(200, {"ok": True, "issue": iss})
                    return

                self._send_json(
                    404, {"ok": False, "error": f"Unknown POST endpoint: {parsed.path}"}
                )
            except PayloadTooLargeError as exc:
                self._send_json(413, {"ok": False, "error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except PermissionError as exc:
                self._send_json(403, {"ok": False, "error": str(exc)})
            except (FileNotFoundError, KeyError) as exc:
                self._send_json(404, {"ok": False, "error": str(exc)})
            except HANDLER_ERRORS as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})

    return WarRoomHandler


def serve_warroom(
    host: str = "127.0.0.1",
    port: int = 8765,
    extra_dirs: list[str] | None = None,
    open_browser: bool = False,
) -> None:
    dirs = [d for d in (extra_dirs or []) if d]
    handler = make_handler(dirs)
    server = ThreadedHTTPServer((host, port), handler)
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"
    print(
        json.dumps({"ok": True, "url": url, "host": host, "port": actual_port}, ensure_ascii=False),
        flush=True,
    )
    if open_browser:
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Start Agent War Room Real-Time Web UI")
    ap.add_argument("--room", action="append", help="Room dir or workspace dir to include")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true")
    ns = ap.parse_args()
    serve_warroom(host=ns.host, port=ns.port, extra_dirs=ns.room, open_browser=ns.open)
