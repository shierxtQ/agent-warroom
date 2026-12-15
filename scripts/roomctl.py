#!/usr/bin/env python3
# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0

"""Multi-agent group chat and atomic JIRA issue War Room orchestrator."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from board_render import compute_active_locks, render_board_html, render_board_markdown
from harnesses import HarnessResult, invoke_seat_harness

logger = logging.getLogger("warroom.ctl")

SINGLE_MSG_MAX_BYTES = 4096
ENVELOPE_HISTORY_MAX_BYTES = 16384
NO_REPLY_TOKEN = "[[NO_REPLY]]"
SEAT_HANDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$")
VALID_HARNESSES = {"host", "agy", "claude", "codex", "mock"}
VALID_ROLES = {"leader", "reviewer", "worker"}
VALID_SEVERITIES = {"P0", "P1", "P2", "P3"}
VALID_KINDS = {"bug", "logic", "design", "perf", "doc", "task"}
VALID_STATUSES = {"OPEN", "CLAIMED", "IN_REVIEW", "CLOSED", "REOPENED", "WONTFIX"}

CLI_ERRORS = (
    FileNotFoundError,
    KeyError,
    OSError,
    PermissionError,
    RuntimeError,
    ValueError,
    json.JSONDecodeError,
    subprocess.CalledProcessError,
)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


@contextlib.contextmanager
def room_flock(room_dir: str) -> Iterator[None]:
    os.makedirs(room_dir, exist_ok=True)
    lock_path = os.path.join(room_dir, "room.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def seat_lock_path(room_dir: str, handle: str) -> str:
    if not SEAT_HANDLE_RE.fullmatch(handle):
        raise ValueError(f"Invalid seat handle: {handle!r}")
    return os.path.join(room_dir, f"wake-{handle.encode().hex()}.lock")


def is_seat_lock_held(room_dir: str, handle: str) -> bool:
    """Return True if another live turn currently holds the per-seat execution lock."""
    try:
        lpath = seat_lock_path(room_dir, handle)
    except ValueError:
        return False
    if not os.path.exists(lpath):
        return False
    try:
        with open(lpath, "a", encoding="utf-8") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def _atomic_write_json(path: str, data: Any) -> None:
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _atomic_write_text(path: str, content: str) -> None:
    tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:6]}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def load_state(room_dir: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    room_path = os.path.join(room_dir, "room.json")
    if not os.path.exists(room_path):
        raise FileNotFoundError(f"Room metadata not found: {room_path}")
    with open(room_path, encoding="utf-8") as f:
        room = json.load(f)

    issues_path = os.path.join(room_dir, "issues.json")
    issues: list[dict[str, Any]] = []
    if os.path.exists(issues_path):
        with open(issues_path, encoding="utf-8") as f:
            issues = json.load(f)

    msgs_path = os.path.join(room_dir, "messages.jsonl")
    messages: list[dict[str, Any]] = []
    if os.path.exists(msgs_path):
        with open(msgs_path, encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    messages.append(json.loads(stripped))
                except json.JSONDecodeError:
                    continue
    return room, issues, messages


def save_state(
    room_dir: str,
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]] | None = None,
) -> None:
    room["updated_at"] = now_iso()
    _atomic_write_json(os.path.join(room_dir, "room.json"), room)
    _atomic_write_json(os.path.join(room_dir, "issues.json"), issues)
    if new_messages:
        msgs_path = os.path.join(room_dir, "messages.jsonl")
        with open(msgs_path, "a", encoding="utf-8") as f:
            for m in new_messages:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
    _atomic_write_text(
        os.path.join(room_dir, "BOARD.md"),
        render_board_markdown(room, issues, messages),
    )
    _atomic_write_text(
        os.path.join(room_dir, "BOARD.html"),
        render_board_html(room, issues, messages),
    )
    try:
        import warroom_server

        warroom_server.register_room_dir(room, room_dir)
    except (ImportError, OSError) as exc:
        logger.debug("Skipped room registry update for %s: %s", room_dir, exc)


def normalize_files(raw_files: Any, workspace: str) -> list[str]:
    if not raw_files:
        return []
    if isinstance(raw_files, str):
        items = [x.strip() for x in raw_files.split(",") if x.strip()]
    elif isinstance(raw_files, list):
        items = [str(x).strip() for x in raw_files if str(x).strip()]
    else:
        return []

    ws_real = os.path.realpath(workspace)
    normed: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = item.strip("`'\"")
        if not cleaned:
            continue
        candidate = cleaned if os.path.isabs(cleaned) else os.path.join(ws_real, cleaned)
        real_c = os.path.realpath(candidate)
        if real_c.startswith(ws_real + os.sep):
            rel = os.path.relpath(real_c, ws_real)
        elif real_c == ws_real:
            rel = "."
        else:
            rel = os.path.normpath(cleaned).lstrip("./") or cleaned
        rel = rel.replace("\\", "/")
        if rel not in seen:
            seen.add(rel)
            normed.append(rel)
    return normed


def mask_markdown_code(text: str) -> str:
    """Mask fenced code blocks and inline code spans so `@handle` inside code never wakes."""
    masked = re.sub(r"```[\s\S]*?```", lambda m: " " * len(m.group(0)), text)
    masked = re.sub(r"~~~[\s\S]*?~~~", lambda m: " " * len(m.group(0)), masked)
    return re.sub(r"`[^`\n]+`", lambda m: " " * len(m.group(0)), masked)


def parse_mentions(
    text: str,
    seats: dict[str, dict[str, Any]],
    sender: str,
    allow_all: bool = False,
) -> list[str]:
    """Extract ordered unique active target seat handles mentioned outside code blocks."""
    if not text:
        return []
    masked = mask_markdown_code(text)
    active_handles = [h for h, s in seats.items() if s.get("status", "active") == "active"]
    if allow_all and re.search(
        r"(?<![A-Za-z0-9_.-])[@＠](?:all|所有人)(?![A-Za-z0-9_-])", masked, re.IGNORECASE
    ):
        return [h for h in active_handles if h != sender]

    sorted_handles = sorted(active_handles, key=len, reverse=True)
    found_spans: list[tuple[int, int, str]] = []
    for handle in sorted_handles:
        pattern = re.compile(rf"(?<![A-Za-z0-9_.-])[@＠]{re.escape(handle)}(?![A-Za-z0-9_-])")
        for m in pattern.finditer(masked):
            s_idx, e_idx = m.span()
            if any(not (e_idx <= a or s_idx >= b) for a, b, _ in found_spans):
                continue
            found_spans.append((s_idx, e_idx, handle))

    found_spans.sort(key=lambda x: x[0])
    ordered: list[str] = []
    for _, _, h in found_spans:
        if h != sender and h not in ordered:
            ordered.append(h)
    return ordered


def has_no_reply_directive(text: str) -> bool:
    masked = mask_markdown_code(text or "")
    return NO_REPLY_TOKEN in masked


def is_pure_no_reply(text: str) -> bool:
    stripped = (text or "").strip()
    return stripped in ("", NO_REPLY_TOKEN)


def _append_msg_in_mem(
    room: dict[str, Any],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    sender: str,
    sender_role: str,
    text: str,
    kind: str = "chat",
    mentions: list[str] | None = None,
    hop: int = 0,
    turn_id: str | None = None,
) -> dict[str, Any]:
    seq = int(room.get("last_seq", 0)) + 1
    room["last_seq"] = seq
    msg: dict[str, Any] = {
        "seq": seq,
        "ts": now_iso(),
        "sender": sender,
        "sender_role": sender_role,
        "kind": kind,
        "mentions": mentions or [],
        "hop": hop,
        "text": text,
    }
    if turn_id:
        msg["turn_id"] = turn_id
    messages.append(msg)
    new_messages.append(msg)
    return msg


def _enqueue_wakes_for_message(
    room: dict[str, Any],
    sender: str,
    sender_role: str,
    explicit_mentions: list[str],
    msg_seq: int,
    hop: int,
    suppress_relay: bool = False,
) -> list[str]:
    del sender_role
    if suppress_relay:
        return []

    seats = room.get("seats", {})
    leader = room.get("leader")
    topology = room.get("routing", {}).get("topology", "managed-mesh")
    pending: dict[str, dict[str, Any]] = room.setdefault("pending_wakes", {})

    targets: list[str] = []
    if sender == "human":
        room["current_hop"] = 0
        room["relay_paused"] = False
        targets = explicit_mentions if explicit_mentions else ([leader] if leader else [])
        next_hop = 0
    elif sender == leader:
        room["current_hop"] = 0
        room["relay_paused"] = False
        targets = explicit_mentions
        next_hop = 0
    else:
        if topology == "strict-hub":
            targets = [leader] if leader and leader != sender else []
        else:
            targets = explicit_mentions
        next_hop = hop + 1

    queued: list[str] = []
    for t in targets:
        seat = seats.get(t)
        if not seat or seat.get("status", "active") != "active" or t == sender:
            continue
        if t not in pending or pending[t].get("in_flight"):
            pending[t] = {
                "since_seq": msg_seq,
                "hop": next_hop,
                "triggered_by": sender,
            }
        else:
            pending[t]["hop"] = max(int(pending[t].get("hop", 0)), next_hop)
        queued.append(t)
    return queued


# ---------------------------------------------------------------------------
# JIRA Issue Operations
# ---------------------------------------------------------------------------


def _next_issue_id(room: dict[str, Any], issues: list[dict[str, Any]]) -> str:
    seq = max(int(room.get("last_issue_num", 0)), len(issues)) + 1
    room["last_issue_num"] = seq
    return f"ISS-{seq:03d}"


def _find_issue(issues: list[dict[str, Any]], issue_id: str) -> dict[str, Any]:
    norm = issue_id.strip().upper()
    for iss in issues:
        if iss["id"].upper() == norm:
            return iss
    raise KeyError(f"Issue '{issue_id}' not found.")


def _require_seat_role(room: dict[str, Any], actor: str) -> str:
    if actor == "human":
        return "leader"
    seat = room.get("seats", {}).get(actor)
    if not seat:
        raise ValueError(
            f"Unknown seat '@{actor}'. Known seats: {list(room.get('seats', {}).keys())}"
        )
    return str(seat.get("role", "worker"))


def op_issue_create(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    title: str,
    severity: str = "P2",
    kind: str = "bug",
    files: Any = None,
    description: str = "",
    assignee: str | None = None,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    title_clean = (title or "").strip()
    if not title_clean:
        raise ValueError("Issue title cannot be empty.")

    if turn_id:
        for existing in issues:
            if existing.get("created_turn_id") == turn_id and existing.get("title") == title_clean:
                return existing

    sev = (severity or "P2").upper()
    if sev not in VALID_SEVERITIES:
        sev = "P2"
    k = (kind or "bug").lower()
    if k not in VALID_KINDS:
        k = "bug"

    norm_f = normalize_files(files, room["workspace"])
    iss_id = _next_issue_id(room, issues)
    iss: dict[str, Any] = {
        "id": iss_id,
        "title": title_clean,
        "severity": sev,
        "kind": k,
        "status": "OPEN",
        "reporter": actor,
        "assignee": None,
        "verifier": None,
        "files": norm_f,
        "description": (description or "").strip(),
        "evidence": "",
        "close_note": "",
        "reopen_reason": "",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "history": [{"ts": now_iso(), "actor": actor, "action": "CREATED", "detail": f"{sev} {k}"}],
    }
    if turn_id:
        iss["created_turn_id"] = turn_id

    if assignee and role == "leader" and assignee in room.get("seats", {}):
        iss["assignee"] = assignee
        iss.setdefault("history", []).append({
            "ts": now_iso(),
            "actor": actor,
            "action": "ASSIGNED",
            "detail": f"@{assignee}",
        })

    issues.append(iss)
    files_note = f" (files: {', '.join(norm_f)})" if norm_f else ""
    assign_note = f" -> assigned @{iss['assignee']}" if iss.get("assignee") else ""
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA CREATED] {iss_id} [{sev}] {title_clean}{files_note}{assign_note}",
        turn_id=turn_id,
    )
    return iss


def op_issue_claim(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    if role == "reviewer":
        raise PermissionError(
            f"Seat '@{actor}' has role 'reviewer' (read-only) and cannot claim or edit issues."
        )
    iss = _find_issue(issues, issue_id)
    if iss["status"] == "CLAIMED" and iss.get("assignee") == actor:
        return iss
    if iss["status"] not in ("OPEN", "REOPENED", "IN_REVIEW"):
        if iss["status"] == "CLAIMED":
            raise RuntimeError(f"{iss['id']} is already CLAIMED by @{iss.get('assignee')}.")
        raise RuntimeError(f"Cannot claim {iss['id']} in status '{iss['status']}'.")

    if room.get("isolation_mode", "file-lock") == "file-lock" and iss.get("files"):
        active_locks = compute_active_locks(issues)
        conflicts = []
        for fpath in iss["files"]:
            holder = active_locks.get(fpath)
            if holder and holder["assignee"] != actor and holder["issue_id"] != iss["id"]:
                conflicts.append(
                    f"'{fpath}' locked by @{holder['assignee']} ({holder['issue_id']})"
                )
        if conflicts:
            raise RuntimeError(
                f"FILE_LOCK_CONFLICT while claiming {iss['id']}: " + "; ".join(conflicts)
            )

    iss["status"] = "CLAIMED"
    iss["assignee"] = actor
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "CLAIMED",
        "detail": "",
    })
    lock_note = (
        f" [locked: {', '.join(iss['files'])}]"
        if room.get("isolation_mode", "file-lock") == "file-lock" and iss.get("files")
        else ""
    )
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA CLAIMED] {iss['id']} claimed by @{actor}{lock_note}",
        turn_id=turn_id,
    )
    return iss


def op_issue_unclaim(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    reason: str = "",
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    iss = _find_issue(issues, issue_id)
    if iss["status"] != "CLAIMED":
        raise RuntimeError(f"{iss['id']} is not CLAIMED (current: {iss['status']}).")
    if iss.get("assignee") != actor and role != "leader":
        raise PermissionError(
            f"Only assignee @{iss.get('assignee')} or leader can unclaim {iss['id']}."
        )

    iss["status"] = "OPEN"
    iss["assignee"] = None
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "UNCLAIMED",
        "detail": reason,
    })
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA UNCLAIMED] {iss['id']} returned to OPEN by @{actor}"
        + (f": {reason}" if reason else ""),
        turn_id=turn_id,
    )
    return iss


def op_issue_resolve(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    evidence: str,
    reviewer: str | None = None,
    turn_id: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    role = _require_seat_role(room, actor)
    if role == "reviewer":
        raise PermissionError(f"Seat '@{actor}' is a read-only reviewer and cannot resolve issues.")
    ev_clean = (evidence or "").strip()
    if not ev_clean:
        raise ValueError(
            "Resolution evidence (diff summary / test result) is required to resolve an issue."
        )

    iss = _find_issue(issues, issue_id)
    if iss["status"] in ("CLOSED", "WONTFIX"):
        raise RuntimeError(f"{iss['id']} is already {iss['status']}.")
    if iss["status"] == "CLAIMED" and iss.get("assignee") not in (None, actor) and role != "leader":
        raise PermissionError(f"{iss['id']} is claimed by @{iss.get('assignee')}, not @{actor}.")

    iss["status"] = "IN_REVIEW"
    iss["assignee"] = actor
    iss["evidence"] = ev_clean
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "IN_REVIEW",
        "detail": ev_clean,
    })

    target_rev = reviewer
    if not target_rev:
        rep = iss.get("reporter")
        if rep and rep != actor and rep in room.get("seats", {}):
            target_rev = rep
        else:
            for h, s in room.get("seats", {}).items():
                if (
                    h != actor
                    and s.get("role") == "reviewer"
                    and s.get("status", "active") == "active"
                ):
                    target_rev = h
                    break

    nudge = f" -> ready for @{target_rev} verification" if target_rev else ""
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA IN_REVIEW] {iss['id']} resolved by @{actor}{nudge} | Evidence: {ev_clean}",
        turn_id=turn_id,
    )
    return iss, target_rev


def op_issue_close(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    note: str = "",
    allow_self_close: bool = False,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    iss = _find_issue(issues, issue_id)
    if iss["status"] == "CLOSED":
        return iss

    if iss.get("assignee") == actor and role != "leader" and not allow_self_close:
        raise PermissionError(
            f"4-eyes verification required: @{actor} resolved {iss['id']} and cannot self-close it. "
            f"Ask reporter @{iss.get('reporter')}, a reviewer, or leader @{room.get('leader')} to close."
        )

    iss["status"] = "CLOSED"
    iss["verifier"] = actor
    if note:
        iss["close_note"] = note.strip()
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "CLOSED",
        "detail": note,
    })
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA CLOSED] {iss['id']} verified & closed by @{actor}"
        + (f" | Note: {note}" if note else ""),
        turn_id=turn_id,
    )
    return iss


def op_issue_reopen(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    reason: str,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    r_clean = (reason or "").strip()
    if not r_clean:
        raise ValueError("Reason is required when reopening an issue.")
    iss = _find_issue(issues, issue_id)
    prev_assignee = iss.get("assignee")
    iss["status"] = "REOPENED"
    iss["reopen_reason"] = r_clean
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "REOPENED",
        "detail": r_clean,
    })
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA REOPENED] {iss['id']} reopened by @{actor}"
        + (f" (prev owner @{prev_assignee})" if prev_assignee else "")
        + f" | Reason: {r_clean}",
        turn_id=turn_id,
    )
    return iss


def op_issue_comment(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    text: str,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    t_clean = (text or "").strip()
    if not t_clean:
        raise ValueError("Comment text cannot be empty.")
    iss = _find_issue(issues, issue_id)
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "COMMENT",
        "detail": t_clean,
    })
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA COMMENT] {iss['id']} by @{actor}: {t_clean}",
        turn_id=turn_id,
    )
    return iss


def op_issue_wontfix(
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    new_messages: list[dict[str, Any]],
    actor: str,
    issue_id: str,
    reason: str,
    turn_id: str | None = None,
) -> dict[str, Any]:
    role = _require_seat_role(room, actor)
    if role != "leader":
        raise PermissionError(
            f"Only the room leader (@{room.get('leader')}) can mark an issue WONTFIX."
        )
    iss = _find_issue(issues, issue_id)
    iss["status"] = "WONTFIX"
    iss["verifier"] = actor
    iss["close_note"] = (reason or "").strip()
    iss["updated_at"] = now_iso()
    iss.setdefault("history", []).append({
        "ts": now_iso(),
        "actor": actor,
        "action": "WONTFIX",
        "detail": reason,
    })
    _append_msg_in_mem(
        room,
        messages,
        new_messages,
        sender=actor,
        sender_role=role,
        kind="issue_event",
        text=f"[JIRA WONTFIX] {iss['id']} marked WONTFIX by leader @{actor}: {reason}",
        turn_id=turn_id,
    )
    return iss


# ---------------------------------------------------------------------------
# Prompt Envelope Builder & `<room_op>` Parser
# ---------------------------------------------------------------------------


ROOM_OP_START = re.compile(r"<room_op>\s*(?=\{)")
ROOM_OP_END = re.compile(r"\s*</room_op>")
ROOM_OP_BOUNDARY = re.compile(r"</?room_op>")


def extract_room_ops(raw_reply: str) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Decode one JSON `<room_op>` block at a time without crossing tag boundaries."""
    source = raw_reply or ""
    ops: list[dict[str, Any]] = []
    errors: list[str] = []
    chat: list[str] = []
    decoder = json.JSONDecoder()
    cursor = 0
    while (start := ROOM_OP_START.search(source, cursor)) is not None:
        chat.append(source[cursor : start.start()])
        location = f"room_op at offset {start.start()}"
        try:
            parsed, end = decoder.raw_decode(source, start.end())
        except (ValueError, RecursionError) as exc:
            errors.append(f"{location}: malformed JSON: {exc}")
            boundary = ROOM_OP_BOUNDARY.search(source, start.end())
            if boundary and boundary.group() == "</room_op>":
                cursor = boundary.end()
            else:
                cursor = start.end()
                newline = source.find("\n", cursor, boundary.start() if boundary else len(source))
                cursor = (
                    newline if newline >= 0 else (boundary.start() if boundary else len(source))
                )
            continue

        close = ROOM_OP_END.match(source, end)
        if close is None:
            errors.append(f"{location}: missing closing tag")
            cursor = end
            continue
        cursor = close.end()
        if isinstance(parsed, dict) and parsed.get("op"):
            ops.append(parsed)
        else:
            errors.append(f"{location}: missing 'op'")
    chat.append(source[cursor:])
    return ops, "".join(chat).strip(), errors


def build_wake_envelope(
    room_dir: str,
    room: dict[str, Any],
    issues: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    handle: str,
) -> tuple[str, int]:
    """Build `<warroom_wake>` incremental prompt for `handle`. Returns `(prompt, max_seq_included)`."""
    seat = room["seats"][handle]
    role = seat["role"]
    leader = room["leader"]
    last_seq = int(seat.get("last_delivered_seq", 0))
    first_wake = seat.get("session_id") is None
    roomctl_path = os.path.abspath(__file__)
    topology = room.get("routing", {}).get("topology", "managed-mesh")
    isolation = room.get("isolation_mode", "file-lock")

    parts: list[str] = []
    parts.append(
        f'<warroom_wake room_id="{room["room_id"]}" you="{handle}" role="{role}" '
        f'leader="{leader}" isolation="{isolation}" topology="{topology}">'
    )

    if room.get("goal"):
        parts.append(f"<goal>{room['goal']}</goal>")

    roster_lines = []
    for h, s in room["seats"].items():
        l_tag = ' leader="true"' if h == leader else ""
        roster_lines.append(
            f'  <member handle="{h}" harness="{s["harness"]}" role="{s["role"]}"{l_tag} '
            f'specialty="{s.get("persona", "")}" />'
        )
    parts.append("<roster>\n" + "\n".join(roster_lines) + "\n</roster>")

    if first_wake:
        role_rule = {
            "reviewer": (
                "You are a READ-ONLY REVIEWER. Do NOT modify workspace files. Inspect files, callers, and tests thoroughly, "
                "file structured JIRA issues for real defects/risks, and verify `IN_REVIEW` fixes (close only when evidence and code hold; reopen with exact failure criteria if incomplete)."
            ),
            "worker": (
                "You are a READ-WRITE WORKER. Claim `OPEN`/`REOPENED` issues BEFORE editing their files (respecting file locks), "
                "implement focused fixes, run linters and verification tests, and mark issues `IN_REVIEW` with concrete test/diff evidence. "
                "You CANNOT self-close issues you fixed (4-eyes rule)."
            ),
            "leader": (
                "You are the ROOM LEADER. Coordinate specialists, arbitrate disputes, verify convergence across all JIRA issues, "
                'and when ready to report back to the human user, emit `<room_op>{"op":"leader_report","summary":"..."}</room_op>`.'
            ),
        }[role]

        routing_rule = (
            f"Strict Hub mode is active: address replies to `@{leader}`."
            if topology == "strict-hub" and handle != leader
            else f"Use plain `@handle` outside backticks to wake teammates for handoffs (e.g. `@{leader}` or a reviewer/worker). "
            f"Do NOT `@mention` someone merely to say thanks. If no action or reply is needed, respond ONLY with `{NO_REPLY_TOKEN}`."
        )

        parts.append(
            "<protocol>\n"
            f"1. ROLE BOUNDARY: {role_rule}\n"
            f"2. WORKSPACE: Your working directory is `{seat.get('cwd') or room['workspace']}`.\n"
            f"3. ROUTING & SILENCE: {routing_rule}\n"
            "4. JIRA OPERATIONS: Emit one or more `<room_op>{...}</room_op>` JSON blocks in your response:\n"
            '   - Create issue: `<room_op>{"op":"issue_create","title":"...","severity":"P0|P1|P2|P3","kind":"bug|logic|design|perf|doc|task","files":["rel/path.py"],"description":"..."}</room_op>`\n'
            '   - Claim issue (worker/leader): `<room_op>{"op":"issue_claim","id":"ISS-001"}</room_op>`\n'
            '   - Submit fix for review (worker/leader): `<room_op>{"op":"issue_resolve","id":"ISS-001","evidence":"pytest 5/5 passed; fixed boundary check in ...","reviewer":"optional_handle"}</room_op>`\n'
            '   - Verify & close (reviewer/leader): `<room_op>{"op":"issue_close","id":"ISS-001","note":"Verified diff and test output"}</room_op>`\n'
            '   - Reject & reopen (reviewer/leader): `<room_op>{"op":"issue_reopen","id":"ISS-001","reason":"Edge case X still fails"}</room_op>`\n'
            '   - Comment on issue: `<room_op>{"op":"issue_comment","id":"ISS-001","text":"..."}</room_op>`\n'
            + (
                f'   - During multi-step shell work, workers/leaders may also run: `python3 "{roomctl_path}" --room "{room_dir}" issue claim ISS-001 --as {handle}`\n'
                if role != "reviewer"
                else ""
            )
            + "5. MAINTAINER-GRADE CODE QUALITY & ANTI-AI-SMELL STANDARDS:\n"
            "   - Write comments, docstrings, and test names about timeless contracts and invariants; NEVER embed War Room ticket IDs (`ISS-001`), review round narration, or conversational notes into code or tests.\n"
            "   - Preserve existing public contracts and defaults; validate resource/subprocess cleanup and narrow exception handling (no silent broad `except Exception: pass`).\n"
            "   - Keep unit tests fast, deterministic, and offline; never weaken failing tests or lock source-file hashes.\n"
            "6. Outside `<room_op>` blocks, write your concise group-chat message to teammates (with `@handle` if handing off).\n"
            "</protocol>"
        )
    else:
        parts.append(
            f"<reminder>Role={role}. Emit `<room_op>{{...}}</room_op>` for JIRA mutations, "
            f"plain `@handle` outside code to wake teammates, or `{NO_REPLY_TOKEN}` if nothing to add. "
            "Keep code and test names free of ticket-ID/review diary narration.</reminder>"
        )

    locks = compute_active_locks(issues)
    board_lines = []
    for iss in issues:
        st = iss["status"]
        files_s = ",".join(iss.get("files", [])) or "-"
        if st in ("CLOSED", "WONTFIX"):
            board_lines.append(
                f"  [{iss['id']}] {st} ({iss['severity']}) {iss['title']} [verified by @{iss.get('verifier')}]"
            )
        else:
            owner = f" assignee=@{iss['assignee']}" if iss.get("assignee") else ""
            ev = f"\n      evidence: {iss['evidence']}" if iss.get("evidence") else ""
            ro = (
                f"\n      reopen_reason: {iss['reopen_reason']}" if iss.get("reopen_reason") else ""
            )
            desc = (iss.get("description") or "")[:360]
            board_lines.append(
                f"  [{iss['id']}] {st} ({iss['severity']}/{iss.get('kind', 'bug')}) reporter=@{iss['reporter']}{owner} files=[{files_s}]\n"
                f"      title: {iss['title']}\n"
                f"      desc: {desc}{ev}{ro}"
            )
    if locks and isolation == "file-lock":
        lock_s = ", ".join(
            f"{f}->@{v['assignee']}({v['issue_id']})" for f, v in sorted(locks.items())
        )
        board_lines.append(f"  ACTIVE_FILE_LOCKS: {lock_s}")
    parts.append(
        "<jira_board>\n"
        + ("\n".join(board_lines) if board_lines else "  (No issues filed yet)")
        + "\n</jira_board>"
    )

    unread = [m for m in messages if int(m["seq"]) > last_seq and m.get("sender") != handle]
    max_seq = int(room.get("last_seq", last_seq))

    formatted_msgs: list[tuple[int, str]] = []
    for m in unread:
        body = m.get("text") or ""
        raw_bytes = body.encode("utf-8")
        if len(raw_bytes) > SINGLE_MSG_MAX_BYTES:
            clipped = raw_bytes[:SINGLE_MSG_MAX_BYTES].decode("utf-8", errors="ignore")
            body = (
                clipped
                + f'\n… [truncated; full message via `python3 "{roomctl_path}" --room "{room_dir}" read --from {m["seq"]} --to {m["seq"]}`]'
            )
        entry = (
            f'  <msg seq="{m["seq"]}" from="{m["sender"]}" role="{m.get("sender_role", "")}" kind="{m.get("kind", "chat")}">\n'
            f"{body}\n"
            f"  </msg>"
        )
        formatted_msgs.append((int(m["seq"]), entry))

    kept_reverse: list[str] = []
    used_bytes = 0
    omitted_seqs: list[int] = []
    for seq_num, entry in reversed(formatted_msgs):
        eb = len(entry.encode("utf-8"))
        if used_bytes + eb > ENVELOPE_HISTORY_MAX_BYTES and kept_reverse:
            omitted_seqs.append(seq_num)
        else:
            kept_reverse.append(entry)
            used_bytes += eb
    kept_entries = list(reversed(kept_reverse))

    if omitted_seqs:
        lo, hi = min(omitted_seqs), max(omitted_seqs)
        parts.append(
            f'<omitted_messages from_seq="{lo}" to_seq="{hi}" count="{len(omitted_seqs)}" />'
        )
    parts.append(
        "<unread_messages>\n"
        + ("\n".join(kept_entries) if kept_entries else "  (No new unread messages)")
        + "\n</unread_messages>"
    )
    parts.append("</warroom_wake>")
    return "\n\n".join(parts), max_seq


# ---------------------------------------------------------------------------
# Git Worktree Helpers (`--isolation worktree`)
# ---------------------------------------------------------------------------


def git_has_head(workspace: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def provision_seat_worktree(
    room_dir: str, room_id: str, workspace: str, handle: str
) -> tuple[str, str]:
    wt_root = os.path.join(room_dir, "worktrees")
    os.makedirs(wt_root, exist_ok=True)
    wt_path = os.path.join(wt_root, handle)
    branch = f"warroom/{room_id}/{handle}"
    if not os.path.exists(wt_path):
        subprocess.run(
            ["git", "-C", workspace, "worktree", "add", "-B", branch, wt_path, "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    return wt_path, branch


# ---------------------------------------------------------------------------
# Single-Seat Wake & Automated Multi-Hop Loop
# ---------------------------------------------------------------------------


def wake_single_seat(room_dir: str, handle: str, timeout_sec: int = 600) -> dict[str, Any]:
    """Hold a stable per-seat inode lock through dispatch and commit across CLI and Web."""
    lock_path = seat_lock_path(room_dir, handle)
    os.makedirs(room_dir, exist_ok=True)
    with open(lock_path, "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"seat": handle, "status": "skipped_busy"}
        return _run_seat_turn(room_dir, handle, timeout_sec)


def _run_seat_turn(room_dir: str, handle: str, timeout_sec: int) -> dict[str, Any]:
    turn_id = f"turn-{uuid.uuid4().hex[:10]}"

    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        seat = room.get("seats", {}).get(handle)
        if not seat:
            raise ValueError(f"Unknown seat '@{handle}'.")
        if seat.get("harness") == "host":
            return {
                "seat": handle,
                "status": "host_turn_required",
                "reason": f"Seat '@{handle}' is bound to the interactive host session.",
            }
        if seat.get("status", "active") != "active":
            return {"seat": handle, "status": "skipped_muted"}

        pending_info = room.get("pending_wakes", {}).get(handle)
        last_seq = int(seat.get("last_delivered_seq", 0))
        unread_non_sys = [
            m
            for m in messages
            if int(m["seq"]) > last_seq and m.get("sender") not in (handle, "system")
        ]
        if not unread_non_sys and (seat.get("session_id") is not None or last_seq > 0):
            room.get("pending_wakes", {}).pop(handle, None)
            seat["last_delivered_seq"] = int(room.get("last_seq", last_seq))
            save_state(room_dir, room, issues, messages)
            return {"seat": handle, "status": "skipped_no_unread"}

        hop = int((pending_info or {}).get("hop", room.get("current_hop", 0)))
        prompt, pre_turn_max_seq = build_wake_envelope(room_dir, room, issues, messages, handle)
        seat_cwd = seat.get("cwd") or room["workspace"]
        harness = seat["harness"]
        role = seat["role"]
        sid = seat.get("session_id")
        model = seat.get("model")
        if pending_info is not None:
            pending_info["in_flight"] = turn_id
            save_state(room_dir, room, issues, messages)

    # Invoke the CLI outside room.lock so parallel turns and in-turn CLI mutations do not block.
    res: HarnessResult = invoke_seat_harness(
        harness=harness,
        prompt=prompt,
        cwd=seat_cwd,
        room_dir=room_dir,
        role=role,
        session_id=sid,
        model=model,
        timeout_sec=timeout_sec,
        env_extra={
            "WARROOM_DIR": room_dir,
            "WARROOM_ACTOR": handle,
            "WARROOM_TURN_ID": turn_id,
        },
    )

    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        seat = room["seats"][handle]
        new_msgs: list[dict[str, Any]] = []

        pending = room.get("pending_wakes", {})
        if pending.get(handle, {}).get("in_flight") == turn_id:
            pending.pop(handle)
        if res.session_id:
            seat["session_id"] = res.session_id

        if not res.ok:
            err_msg = f"[SYSTEM ERROR] Wake failed for @{handle} ({harness}): {res.error}"
            _append_msg_in_mem(
                room, messages, new_msgs, "system", "system", err_msg, kind="system", hop=hop
            )
            save_state(room_dir, room, issues, messages, new_msgs)
            return {"seat": handle, "status": "error", "error": res.error}

        ops, cleaned_text, parse_errors = extract_room_ops(res.reply_text)
        applied_ops: list[dict[str, Any]] = []
        op_errors: list[str] = list(parse_errors)
        auto_nudge_targets: list[str] = []
        leader_report_summary: str | None = None

        for op_obj in ops:
            op_name = str(op_obj.get("op", "")).strip()
            try:
                if op_name == "issue_create":
                    created = op_issue_create(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        title=str(op_obj.get("title", "")),
                        severity=str(op_obj.get("severity", "P2")),
                        kind=str(op_obj.get("kind", "bug")),
                        files=op_obj.get("files"),
                        description=str(op_obj.get("description", "")),
                        assignee=op_obj.get("assignee"),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": created["id"]})
                elif op_name == "issue_claim":
                    claimed = op_issue_claim(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": claimed["id"]})
                elif op_name == "issue_unclaim":
                    unclaimed = op_issue_unclaim(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        reason=str(op_obj.get("reason", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": unclaimed["id"]})
                elif op_name == "issue_resolve":
                    resolved, suggested_rev = op_issue_resolve(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        evidence=str(op_obj.get("evidence", "")),
                        reviewer=op_obj.get("reviewer"),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": resolved["id"]})
                    if suggested_rev and suggested_rev not in auto_nudge_targets:
                        auto_nudge_targets.append(suggested_rev)
                elif op_name == "issue_close":
                    closed = op_issue_close(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        note=str(op_obj.get("note", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": closed["id"]})
                elif op_name == "issue_reopen":
                    reopened = op_issue_reopen(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        reason=str(op_obj.get("reason", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": reopened["id"]})
                    prev_owner = reopened.get("assignee")
                    if prev_owner and prev_owner != handle and prev_owner not in auto_nudge_targets:
                        auto_nudge_targets.append(prev_owner)
                elif op_name == "issue_comment":
                    commented = op_issue_comment(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        text=str(op_obj.get("text", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": commented["id"]})
                elif op_name == "issue_wontfix":
                    wf = op_issue_wontfix(
                        room,
                        issues,
                        messages,
                        new_msgs,
                        actor=handle,
                        issue_id=str(op_obj.get("id", "")),
                        reason=str(op_obj.get("reason", "")),
                        turn_id=turn_id,
                    )
                    applied_ops.append({"op": op_name, "id": wf["id"]})
                elif op_name == "leader_report":
                    if seat["role"] != "leader":
                        raise PermissionError("Only the room leader can emit leader_report.")
                    leader_report_summary = str(op_obj.get("summary", "")).strip()
                    room["last_leader_report"] = {
                        "ts": now_iso(),
                        "leader": handle,
                        "summary": leader_report_summary,
                    }
                    applied_ops.append({"op": "leader_report"})
                else:
                    op_errors.append(f"Unknown room_op '{op_name}'")
            except (KeyError, OSError, PermissionError, RuntimeError, ValueError) as exc:
                op_errors.append(f"{op_name} failed: {exc}")

        if op_errors:
            _append_msg_in_mem(
                room,
                messages,
                new_msgs,
                sender="system",
                sender_role="system",
                kind="system",
                text=f"[OP WARNING for @{handle}] " + " | ".join(op_errors),
                hop=hop,
                turn_id=turn_id,
            )

        already_cli_posted = any(
            m.get("turn_id") == turn_id and m.get("sender") == handle and m.get("kind") == "chat"
            for m in messages
        )

        suppress_relay = has_no_reply_directive(cleaned_text) or (leader_report_summary is not None)
        explicit_mentions: list[str] = []

        if not is_pure_no_reply(cleaned_text):
            post_body = cleaned_text.replace(NO_REPLY_TOKEN, "").strip()
            if post_body and not already_cli_posted:
                explicit_mentions = parse_mentions(
                    post_body,
                    room["seats"],
                    sender=handle,
                    allow_all=(handle == room.get("leader")),
                )
                chat_msg = _append_msg_in_mem(
                    room,
                    messages,
                    new_msgs,
                    sender=handle,
                    sender_role=seat["role"],
                    kind="report" if leader_report_summary else "chat",
                    text=post_body,
                    mentions=explicit_mentions,
                    hop=hop,
                    turn_id=turn_id,
                )
                msg_seq = chat_msg["seq"]
            else:
                msg_seq = int(room.get("last_seq", pre_turn_max_seq))
        elif leader_report_summary:
            rep_msg = _append_msg_in_mem(
                room,
                messages,
                new_msgs,
                sender=handle,
                sender_role=seat["role"],
                kind="report",
                text=leader_report_summary,
                hop=hop,
                turn_id=turn_id,
            )
            msg_seq = rep_msg["seq"]
        else:
            msg_seq = int(room.get("last_seq", pre_turn_max_seq))

        seat["last_delivered_seq"] = max(int(seat.get("last_delivered_seq", 0)), pre_turn_max_seq)
        concurrent_other = any(
            int(m["seq"]) > pre_turn_max_seq and m.get("sender") not in (handle, "system")
            for m in messages
        )
        if not concurrent_other:
            seat["last_delivered_seq"] = int(room.get("last_seq", pre_turn_max_seq))

        combined_targets = list(explicit_mentions)
        for nt in auto_nudge_targets:
            if nt not in combined_targets and nt != handle:
                combined_targets.append(nt)

        woken = _enqueue_wakes_for_message(
            room,
            sender=handle,
            sender_role=seat["role"],
            explicit_mentions=combined_targets,
            msg_seq=msg_seq,
            hop=hop,
            suppress_relay=suppress_relay,
        )

        leader = room.get("leader")
        if (
            handle != leader
            and leader
            and not suppress_relay
            and not woken
            and all(info.get("in_flight") for info in room.get("pending_wakes", {}).values())
            and (applied_ops or not is_pure_no_reply(cleaned_text) or already_cli_posted)
        ):
            room.setdefault("pending_wakes", {})[leader] = {
                "since_seq": msg_seq,
                "hop": hop + 1,
                "triggered_by": handle,
            }
            woken.append(leader)

        room["current_hop"] = hop + 1
        save_state(room_dir, room, issues, messages, new_msgs)
        return {
            "seat": handle,
            "status": "ok",
            "session_id": seat.get("session_id"),
            "applied_ops": applied_ops,
            "op_errors": op_errors,
            "woken": woken,
            "leader_report": leader_report_summary,
        }


def run_room_loop(
    room_dir: str,
    max_hops: int | None = None,
    parallel: bool = True,
    timeout_sec: int = 600,
) -> dict[str, Any]:
    """Run internal multi-agent discussion and JIRA turns until convergence, host handoff, or hop limit."""
    history: list[dict[str, Any]] = []
    hops_executed = 0

    with room_flock(room_dir):
        room, _, _ = load_state(room_dir)
        hop_limit = (
            max_hops if max_hops is not None else int(room.get("routing", {}).get("max_hops", 8))
        )

    while hops_executed < hop_limit:
        with room_flock(room_dir):
            room, issues, messages = load_state(room_dir)
            if room.get("relay_paused"):
                return {
                    "stop_reason": "relay_paused",
                    "hops_executed": hops_executed,
                    "turns": history,
                }
            pending: dict[str, dict[str, Any]] = dict(room.get("pending_wakes", {}))
            if not pending:
                return {
                    "stop_reason": "converged_idle",
                    "hops_executed": hops_executed,
                    "turns": history,
                }

            seats = room["seats"]
            cli_ready = [
                h
                for h in pending
                if seats.get(h, {}).get("harness") != "host"
                and seats.get(h, {}).get("status", "active") == "active"
            ]
            host_waiting = [h for h in pending if seats.get(h, {}).get("harness") == "host"]

            if not cli_ready and host_waiting:
                return {
                    "stop_reason": "host_turn_ready",
                    "host_seats": host_waiting,
                    "hops_executed": hops_executed,
                    "turns": history,
                }
            if not cli_ready:
                return {
                    "stop_reason": "no_active_targets",
                    "hops_executed": hops_executed,
                    "turns": history,
                }

            all_reviewers = all(seats[h]["role"] == "reviewer" for h in cli_ready)
            all_wt_workers = room.get("isolation_mode") == "worktree" and all(
                seats[h]["role"] == "worker" for h in cli_ready
            )
            can_parallel = parallel and len(cli_ready) > 1 and (all_reviewers or all_wt_workers)

        if can_parallel:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(cli_ready))) as pool:
                futures = [
                    pool.submit(wake_single_seat, room_dir, seat, timeout_sec) for seat in cli_ready
                ]
                results = [future.result() for future in concurrent.futures.as_completed(futures)]
        else:
            results = [wake_single_seat(room_dir, cli_ready[0], timeout_sec=timeout_sec)]

        history.extend(results)
        completed = [result for result in results if result["status"] != "skipped_busy"]
        hops_executed += len(completed)
        if not completed:
            return {"stop_reason": "seats_busy", "hops_executed": hops_executed, "turns": history}
        for result in completed:
            if result.get("leader_report"):
                return {
                    "stop_reason": "leader_reported",
                    "leader_report": result["leader_report"],
                    "hops_executed": hops_executed,
                    "turns": history,
                }

    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        room["relay_paused"] = True
        new_msgs: list[dict[str, Any]] = []
        _append_msg_in_mem(
            room,
            messages,
            new_msgs,
            sender="system",
            sender_role="system",
            kind="system",
            text=f"[CIRCUIT BREAKER] Reached max_hops={hop_limit}; paused internal auto-relay for Leader/human review.",
        )
        save_state(room_dir, room, issues, messages, new_msgs)

    return {
        "stop_reason": "max_hops_reached",
        "hops_executed": hops_executed,
        "turns": history,
    }


# ---------------------------------------------------------------------------
# CLI Command Handlers
# ---------------------------------------------------------------------------


def parse_seat_spec(spec: str) -> dict[str, str]:
    """Parse `handle:harness:role[:persona]`."""
    parts = spec.split(":", 3)
    if len(parts) < 3:
        raise ValueError(
            f"Invalid --seat '{spec}'. Expected format: handle:harness:role[:persona] "
            f"(e.g. claude:claude:reviewer:'Strict logic auditor')"
        )
    handle, harness, role = (
        parts[0].strip().lstrip("@"),
        parts[1].strip().lower(),
        parts[2].strip().lower(),
    )
    persona = parts[3].strip() if len(parts) > 3 else ""
    if not SEAT_HANDLE_RE.fullmatch(handle):
        raise ValueError(f"Invalid seat handle '{handle}' (use 1-24 alphanumeric, '-', '_').")
    if harness not in VALID_HARNESSES:
        raise ValueError(f"Invalid harness '{harness}'. Must be one of {sorted(VALID_HARNESSES)}.")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role '{role}'. Must be one of {sorted(VALID_ROLES)}.")
    return {"handle": handle, "harness": harness, "role": role, "persona": persona}


def cmd_init(args: argparse.Namespace) -> int:
    workspace = os.path.abspath(os.path.expanduser(args.workspace))
    if not os.path.isdir(workspace):
        raise FileNotFoundError(f"Workspace directory does not exist: {workspace}")

    room_id = (
        args.room_id or dt.datetime.now().strftime("room-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    )
    room_dir = (
        os.path.abspath(os.path.expanduser(args.room))
        if args.room
        else os.path.join(workspace, ".warroom", room_id)
    )

    seats: dict[str, dict[str, Any]] = {}
    for spec in args.seat:
        parsed = parse_seat_spec(spec)
        h = parsed["handle"]
        if h in seats:
            raise ValueError(f"Duplicate seat handle '{h}'.")
        seats[h] = {
            "handle": h,
            "harness": parsed["harness"],
            "role": parsed["role"],
            "persona": parsed["persona"],
            "model": None,
            "session_id": None,
            "cwd": workspace,
            "branch": None,
            "last_delivered_seq": 0,
            "status": "active",
        }

    if args.model_map:
        for item in args.model_map:
            if "=" not in item:
                raise ValueError(f"Invalid --model-map '{item}', expected handle=model.")
            h, m = item.split("=", 1)
            h = h.strip().lstrip("@")
            if h not in seats:
                raise ValueError(f"Unknown seat '{h}' in --model-map.")
            seats[h]["model"] = m.strip()

    leader = args.leader.strip().lstrip("@")
    if leader not in seats:
        raise ValueError(
            f"Leader '@{leader}' must be one of the configured --seat handles: {list(seats)}"
        )
    seats[leader]["role"] = "leader"

    requested_iso = args.isolation
    effective_iso = requested_iso
    notices: list[str] = []
    if requested_iso == "worktree":
        if not git_has_head(workspace):
            effective_iso = "file-lock"
            notices.append(
                "Workspace is not a committed Git repository; automatically degraded isolation from 'worktree' to 'file-lock'."
            )
        else:
            for h, s in seats.items():
                if s["role"] == "worker" and s["harness"] != "host":
                    wt_path, branch = provision_seat_worktree(room_dir, room_id, workspace, h)
                    s["cwd"] = wt_path
                    s["branch"] = branch

    room: dict[str, Any] = {
        "room_id": room_id,
        "title": args.title or room_id,
        "goal": args.goal or "",
        "workspace": workspace,
        "room_dir": room_dir,
        "leader": leader,
        "isolation_mode": effective_iso,
        "routing": {
            "leader_mode": True,
            "topology": args.topology,
            "max_hops": args.max_hops,
        },
        "seats": seats,
        "pending_wakes": {},
        "last_seq": 0,
        "last_issue_num": 0,
        "current_hop": 0,
        "relay_paused": False,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }

    with room_flock(room_dir):
        messages: list[dict[str, Any]] = []
        new_msgs: list[dict[str, Any]] = []
        for note in notices:
            _append_msg_in_mem(room, messages, new_msgs, "system", "system", note, kind="system")
        save_state(room_dir, room, [], messages, new_msgs)

    print(
        json.dumps(
            {
                "ok": True,
                "room_id": room_id,
                "room_dir": room_dir,
                "leader": leader,
                "isolation_mode": effective_iso,
                "topology": args.topology,
                "seats": {
                    h: {"harness": s["harness"], "role": s["role"], "cwd": s["cwd"]}
                    for h, s in seats.items()
                },
                "board_md": os.path.join(room_dir, "BOARD.md"),
                "board_html": os.path.join(room_dir, "BOARD.html"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
    counts: dict[str, int] = {}
    for iss in issues:
        st = iss.get("status", "OPEN")
        counts[st] = counts.get(st, 0) + 1
    out = {
        "room_id": room["room_id"],
        "title": room.get("title"),
        "leader": room["leader"],
        "isolation_mode": room["isolation_mode"],
        "topology": room.get("routing", {}).get("topology"),
        "last_seq": room.get("last_seq", 0),
        "relay_paused": room.get("relay_paused", False),
        "pending_wakes": room.get("pending_wakes", {}),
        "issue_counts": counts,
        "active_locks": compute_active_locks(issues),
        "seats": {
            h: {
                "harness": s["harness"],
                "role": s["role"],
                "session_id": s.get("session_id"),
                "last_delivered_seq": s.get("last_delivered_seq", 0),
            }
            for h, s in room["seats"].items()
        },
        "last_leader_report": room.get("last_leader_report"),
        "total_messages": len(messages),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    sender = (args.actor or os.environ.get("WARROOM_ACTOR") or "human").strip().lstrip("@")
    turn_id = os.environ.get("WARROOM_TURN_ID")
    text = args.message
    if args.message_file:
        if args.message_file == "-":
            text = sys.stdin.read()
        else:
            with open(os.path.expanduser(args.message_file), encoding="utf-8") as f:
                text = f.read()
    text = (text or "").strip()
    if not text:
        raise ValueError("Message cannot be empty.")

    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        new_msgs: list[dict[str, Any]] = []
        if args.notice:
            msg = _append_msg_in_mem(
                room, messages, new_msgs, "system", "system", text, kind="system"
            )
            woken: list[str] = []
        else:
            role = "human" if sender == "human" else _require_seat_role(room, sender)
            explicit = parse_mentions(
                text,
                room["seats"],
                sender=sender,
                allow_all=(sender in ("human", room["leader"])),
            )
            if args.to:
                for extra in args.to:
                    eh = extra.strip().lstrip("@")
                    if eh in room["seats"] and eh != sender and eh not in explicit:
                        explicit.append(eh)
            hop = 0 if sender == "human" else int(room.get("current_hop", 0))
            msg = _append_msg_in_mem(
                room,
                messages,
                new_msgs,
                sender=sender,
                sender_role=role,
                kind="chat",
                text=text.replace(NO_REPLY_TOKEN, "").strip() or text,
                mentions=explicit,
                hop=hop,
                turn_id=turn_id,
            )
            if sender in room["seats"] and not turn_id:
                room["seats"][sender]["last_delivered_seq"] = msg["seq"]
                room.get("pending_wakes", {}).pop(sender, None)
            woken = _enqueue_wakes_for_message(
                room,
                sender=sender,
                sender_role=role,
                explicit_mentions=explicit,
                msg_seq=msg["seq"],
                hop=hop,
                suppress_relay=has_no_reply_directive(text),
            )
        save_state(room_dir, room, issues, messages, new_msgs)

    print(json.dumps({"ok": True, "seq": msg["seq"], "woken": woken}, ensure_ascii=False))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    with room_flock(room_dir):
        _, _, messages = load_state(room_dir)
    filtered = messages
    if args.from_seq is not None:
        filtered = [m for m in filtered if int(m["seq"]) >= args.from_seq]
    if args.to_seq is not None:
        filtered = [m for m in filtered if int(m["seq"]) <= args.to_seq]
    if args.limit is not None and args.limit > 0:
        filtered = filtered[-args.limit :]

    if args.format == "json":
        print(json.dumps(filtered, ensure_ascii=False, indent=2))
    else:
        for m in filtered:
            print(
                f"[#{m['seq']}] {m['ts']} @{m['sender']} ({m.get('sender_role', '')}): {m['text']}"
            )
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    handle = args.seat.strip().lstrip("@")
    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        if handle not in room["seats"]:
            raise ValueError(f"Unknown seat '@{handle}'.")
        envelope, max_seq = build_wake_envelope(room_dir, room, issues, messages, handle)
        if args.ack:
            room["seats"][handle]["last_delivered_seq"] = max_seq
            room.get("pending_wakes", {}).pop(handle, None)
            save_state(room_dir, room, issues, messages)
    print(envelope)
    return 0


def cmd_issue(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    actor = (
        (getattr(args, "actor", None) or os.environ.get("WARROOM_ACTOR") or "human")
        .strip()
        .lstrip("@")
    )
    turn_id = os.environ.get("WARROOM_TURN_ID")
    sub = args.issue_cmd

    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)
        new_msgs: list[dict[str, Any]] = []

        if sub == "list":
            statuses = (
                {s.strip().upper() for s in args.status.split(",") if s.strip()}
                if args.status
                else None
            )
            selected = [i for i in issues if not statuses or i["status"] in statuses]
            print(json.dumps(selected, ensure_ascii=False, indent=2))
            return 0

        if sub == "show":
            iss = _find_issue(issues, args.id)
            print(json.dumps(iss, ensure_ascii=False, indent=2))
            return 0

        if sub == "create":
            iss = op_issue_create(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                title=args.title,
                severity=args.severity,
                kind=args.kind,
                files=args.files,
                description=args.desc or "",
                assignee=args.assignee.lstrip("@") if args.assignee else None,
                turn_id=turn_id,
            )
        elif sub == "claim":
            iss = op_issue_claim(
                room, issues, messages, new_msgs, actor=actor, issue_id=args.id, turn_id=turn_id
            )
        elif sub == "unclaim":
            iss = op_issue_unclaim(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                reason=args.reason or "",
                turn_id=turn_id,
            )
        elif sub == "resolve":
            rev = args.reviewer.lstrip("@") if args.reviewer else None
            iss, target_rev = op_issue_resolve(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                evidence=args.evidence,
                reviewer=rev,
                turn_id=turn_id,
            )
            if target_rev:
                _enqueue_wakes_for_message(
                    room,
                    sender=actor,
                    sender_role=_require_seat_role(room, actor),
                    explicit_mentions=[target_rev],
                    msg_seq=int(room["last_seq"]),
                    hop=int(room.get("current_hop", 0)),
                )
        elif sub == "close":
            iss = op_issue_close(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                note=args.note or "",
                allow_self_close=args.allow_self_close,
                turn_id=turn_id,
            )
        elif sub == "reopen":
            iss = op_issue_reopen(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                reason=args.reason,
                turn_id=turn_id,
            )
        elif sub == "comment":
            iss = op_issue_comment(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                text=args.text,
                turn_id=turn_id,
            )
        elif sub == "wontfix":
            iss = op_issue_wontfix(
                room,
                issues,
                messages,
                new_msgs,
                actor=actor,
                issue_id=args.id,
                reason=args.reason,
                turn_id=turn_id,
            )
        else:
            raise ValueError(f"Unknown issue subcommand '{sub}'")

        save_state(room_dir, room, issues, messages, new_msgs)
        print(json.dumps({"ok": True, "issue": iss}, ensure_ascii=False, indent=2))
        return 0


def cmd_wake(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    res = wake_single_seat(room_dir, args.seat.strip().lstrip("@"), timeout_sec=args.timeout)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") != "error" else 1


def cmd_loop(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    res = run_room_loop(
        room_dir,
        max_hops=args.max_hops,
        parallel=not args.no_parallel,
        timeout_sec=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """Print a concise Leader Executive Summary for the user without internal log noise."""
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)

    closed = [i for i in issues if i["status"] == "CLOSED"]
    in_rev = [i for i in issues if i["status"] == "IN_REVIEW"]
    active = [i for i in issues if i["status"] in ("OPEN", "REOPENED", "CLAIMED")]
    wontfix = [i for i in issues if i["status"] == "WONTFIX"]

    lines = [
        f"## Leader Executive Summary — {room.get('title')}",
        f"- **Leader**: `@{room['leader']}` | **Total Issues**: {len(issues)} "
        f"(Closed: {len(closed)}, In Review: {len(in_rev)}, Open/Claimed: {len(active)}, Won't Fix: {len(wontfix)}) "
        f"| **Internal Turns**: {len(messages)} messages",
        "",
    ]
    if room.get("last_leader_report"):
        lines.append("### Leader Conclusion")
        lines.append(room["last_leader_report"]["summary"])
        lines.append("")

    if closed:
        lines.append("### Verified & Closed Issues")
        for i in closed:
            lines.append(
                f"- **`{i['id']}` [{i['severity']}] {i['title']}** — "
                f"Fixed by `@{i.get('assignee')}`, verified by `@{i.get('verifier')}`. "
                f"Evidence: _{i.get('evidence', '-')}_"
            )
        lines.append("")

    if in_rev or active:
        lines.append("### Remaining / Needs Attention")
        for i in in_rev + active:
            owner = f" (owner `@{i['assignee']}`)" if i.get("assignee") else ""
            lines.append(f"- **`{i['id']}` [{i['severity']}] `{i['status']}` {i['title']}**{owner}")
        lines.append("")

    lines.append(f"- **Kanban Markdown**: `{os.path.join(room_dir, 'BOARD.md')}`")
    lines.append(f"- **Interactive HTML Board**: `{os.path.join(room_dir, 'BOARD.html')}`")
    print("\n".join(lines))
    return 0


def cmd_worktree(args: argparse.Namespace) -> int:
    room_dir = os.path.abspath(os.path.expanduser(args.room))
    with room_flock(room_dir):
        room, issues, messages = load_state(room_dir)

    ws = room["workspace"]
    sub = args.wt_cmd
    if sub == "status":
        rows = []
        for h, s in room["seats"].items():
            if s.get("branch") and os.path.isdir(s.get("cwd", "")):
                st = subprocess.run(
                    ["git", "-C", s["cwd"], "status", "--short"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
                diff_stat = subprocess.run(
                    ["git", "-C", s["cwd"], "diff", "--stat", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
                rows.append({
                    "seat": h,
                    "branch": s["branch"],
                    "cwd": s["cwd"],
                    "status": st,
                    "diff_stat": diff_stat,
                })
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if sub == "diff":
        h = args.seat.strip().lstrip("@")
        s = room["seats"].get(h)
        if not s or not s.get("branch"):
            raise ValueError(f"Seat '@{h}' does not have an isolated Git worktree.")
        proc = subprocess.run(
            ["git", "-C", s["cwd"], "diff"], capture_output=True, text=True, check=False
        )
        print(proc.stdout)
        return 0

    if sub == "cleanup":
        removed = []
        for h, s in room["seats"].items():
            wt = s.get("cwd")
            if s.get("branch") and wt and wt != ws and os.path.exists(wt):
                subprocess.run(
                    ["git", "-C", ws, "worktree", "remove", "--force", wt],
                    capture_output=True,
                    check=False,
                )
                removed.append(h)
                s["cwd"] = ws
        with room_flock(room_dir):
            save_state(room_dir, room, issues, messages)
        print(json.dumps({"ok": True, "removed_worktrees": removed}, ensure_ascii=False))
        return 0

    raise ValueError(f"Unknown worktree command '{sub}'")


def cmd_serve(args: argparse.Namespace) -> int:
    import warroom_server

    extra = [args.room] if getattr(args, "room", None) else []
    warroom_server.serve_warroom(
        host=args.host,
        port=args.port,
        extra_dirs=extra,
        open_browser=args.open,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Multi-Agent Group Chat & JIRA War Room Controller")
    p.add_argument(
        "--room", help="Room directory path (can also follow subcommand or use $WARROOM_DIR)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize a new multi-agent war room")
    p_init.add_argument("--workspace", required=True, help="Target project directory")
    p_init.add_argument(
        "--room", help="Explicit room storage directory (defaults to <workspace>/.warroom/<id>)"
    )
    p_init.add_argument("--room-id", help="Optional custom room slug")
    p_init.add_argument("--title", help="Human-readable room title")
    p_init.add_argument("--goal", help="High-level mission objective")
    p_init.add_argument("--leader", required=True, help="Handle of the designated Leader seat")
    p_init.add_argument(
        "--seat",
        action="append",
        required=True,
        help="Seat spec `handle:harness:role[:persona]` (repeatable; harness in host|agy|claude|codex)",
    )
    p_init.add_argument(
        "--model-map", action="append", help="Optional per-seat model override `handle=model`"
    )
    p_init.add_argument(
        "--isolation",
        choices=["file-lock", "worktree"],
        default="file-lock",
        help="Conflict isolation mode (default: file-lock; worktree creates per-worker git worktrees)",
    )
    p_init.add_argument(
        "--topology",
        choices=["managed-mesh", "strict-hub"],
        default="managed-mesh",
        help="Leader routing topology (managed-mesh allows bounded peer handoffs; strict-hub routes only to leader)",
    )
    p_init.add_argument(
        "--max-hops", type=int, default=8, help="Circuit breaker hop limit per round"
    )

    for name in ("status", "report"):
        sp = sub.add_parser(name)
        sp.add_argument("--room", default=os.environ.get("WARROOM_DIR"))

    p_post = sub.add_parser("post", help="Post a message to the group timeline")
    p_post.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    p_post.add_argument("--as", dest="actor", help="Sender seat handle or 'human'")
    p_post.add_argument("--to", action="append", help="Explicit target seat handle(s)")
    p_post.add_argument("--notice", action="store_true", help="Post a non-waking system notice")
    p_post.add_argument("--message", "-m", help="Message body")
    p_post.add_argument("--message-file", help="Read message body from file or '-' for stdin")

    p_read = sub.add_parser("read", help="Read group chat messages")
    p_read.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    p_read.add_argument("--from", dest="from_seq", type=int)
    p_read.add_argument("--to", dest="to_seq", type=int)
    p_read.add_argument("--limit", type=int, default=30)
    p_read.add_argument("--format", choices=["text", "json"], default="text")

    p_inbox = sub.add_parser("inbox", help="Render incremental unread wake envelope for a seat")
    p_inbox.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    p_inbox.add_argument("--for", dest="seat", required=True)
    p_inbox.add_argument("--ack", action="store_true", help="Advance cursor and clear pending wake")

    p_iss = sub.add_parser("issue", help="JIRA-style issue operations")
    p_iss.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    iss_sub = p_iss.add_subparsers(dest="issue_cmd", required=True)

    ic = iss_sub.add_parser("create")
    ic.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    ic.add_argument("--as", dest="actor")
    ic.add_argument("--title", required=True)
    ic.add_argument("--severity", default="P2")
    ic.add_argument("--kind", default="bug")
    ic.add_argument("--files", help="Comma-separated relative file paths")
    ic.add_argument("--desc", default="")
    ic.add_argument("--assignee")

    il = iss_sub.add_parser("list")
    il.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    il.add_argument("--status", help="Comma-separated status filter (e.g. OPEN,CLAIMED,IN_REVIEW)")

    ish = iss_sub.add_parser("show")
    ish.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    ish.add_argument("id")

    icl = iss_sub.add_parser("claim")
    icl.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    icl.add_argument("id")
    icl.add_argument("--as", dest="actor")

    iuc = iss_sub.add_parser("unclaim")
    iuc.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    iuc.add_argument("id")
    iuc.add_argument("--as", dest="actor")
    iuc.add_argument("--reason", default="")

    irv = iss_sub.add_parser("resolve")
    irv.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    irv.add_argument("id")
    irv.add_argument("--as", dest="actor")
    irv.add_argument("--evidence", required=True)
    irv.add_argument("--reviewer")

    ico = iss_sub.add_parser("close")
    ico.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    ico.add_argument("id")
    ico.add_argument("--as", dest="actor")
    ico.add_argument("--note", default="")
    ico.add_argument("--allow-self-close", action="store_true")

    iro = iss_sub.add_parser("reopen")
    iro.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    iro.add_argument("id")
    iro.add_argument("--as", dest="actor")
    iro.add_argument("--reason", required=True)

    icm = iss_sub.add_parser("comment")
    icm.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    icm.add_argument("id")
    icm.add_argument("--as", dest="actor")
    icm.add_argument("--text", required=True)

    iwf = iss_sub.add_parser("wontfix")
    iwf.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    iwf.add_argument("id")
    iwf.add_argument("--as", dest="actor")
    iwf.add_argument("--reason", required=True)

    p_wake = sub.add_parser("wake", help="Wake one specific CLI seat for a single turn")
    p_wake.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    p_wake.add_argument("--seat", required=True)
    p_wake.add_argument("--timeout", type=int, default=600)

    p_loop = sub.add_parser("loop", help="Run automated internal agent discussion & JIRA loop")
    p_loop.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    p_loop.add_argument("--max-hops", type=int)
    p_loop.add_argument("--no-parallel", action="store_true")
    p_loop.add_argument("--timeout", type=int, default=600)

    p_wt = sub.add_parser("worktree", help="Inspect or clean up managed Git worktrees")
    p_wt.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    wt_sub = p_wt.add_subparsers(dest="wt_cmd", required=True)
    wts = wt_sub.add_parser("status")
    wts.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    wtd = wt_sub.add_parser("diff")
    wtd.add_argument("--room", default=os.environ.get("WARROOM_DIR"))
    wtd.add_argument("--seat", required=True)
    wtc = wt_sub.add_parser("cleanup")
    wtc.add_argument("--room", default=os.environ.get("WARROOM_DIR"))

    p_srv = sub.add_parser("serve", help="Launch real-time SSE Web War Room dashboard")
    p_srv.add_argument(
        "--room", default=os.environ.get("WARROOM_DIR"), help="Optional initial room/workspace dir"
    )
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8765)
    p_srv.add_argument("--open", action="store_true", help="Open Web UI in default browser")

    return p


def main() -> int:
    argv = sys.argv[1:]
    extracted_room: str | None = None
    cleaned_argv: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--room" and i + 1 < len(argv):
            extracted_room = argv[i + 1]
            i += 2
        elif argv[i].startswith("--room="):
            extracted_room = argv[i].split("=", 1)[1]
            i += 1
        else:
            cleaned_argv.append(argv[i])
            i += 1

    parser = build_parser()
    args = parser.parse_args(cleaned_argv)
    if extracted_room:
        args.room = extracted_room
    if args.cmd not in ("init", "serve") and not getattr(args, "room", None):
        parser.error("--room <room_dir> (or $WARROOM_DIR) is required.")

    dispatch = {
        "init": cmd_init,
        "status": cmd_status,
        "post": cmd_post,
        "read": cmd_read,
        "inbox": cmd_inbox,
        "issue": cmd_issue,
        "wake": cmd_wake,
        "loop": cmd_loop,
        "report": cmd_report,
        "worktree": cmd_worktree,
        "serve": cmd_serve,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except CLI_ERRORS as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
