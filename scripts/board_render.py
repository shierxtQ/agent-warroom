#!/usr/bin/env python3
"""Markdown and standalone HTML Kanban + Group Chat renderer for agent-warroom."""

from __future__ import annotations

import html
import json
from typing import Any, Dict, List


SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def compute_active_locks(issues: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Return {rel_file_path: {'issue_id': ..., 'assignee': ...}} for CLAIMED issues."""
    locks: Dict[str, Dict[str, str]] = {}
    for iss in issues:
        if iss.get("status") == "CLAIMED" and iss.get("assignee"):
            for fpath in iss.get("files", []):
                locks[fpath] = {
                    "issue_id": iss["id"],
                    "assignee": iss["assignee"],
                }
    return locks


def render_board_markdown(
    room: Dict[str, Any],
    issues: List[Dict[str, Any]],
    messages: List[Dict[str, Any]],
) -> str:
    """Render GitHub-Flavored Markdown Kanban board + lock table + recent chat log."""
    lines: List[str] = []
    title = room.get("title") or room.get("room_id", "War Room")
    lines.append(f"# {title} — Multi-Agent War Room Board")
    lines.append("")
    lines.append(
        f"- **Room ID**: `{room.get('room_id')}` | "
        f"**Leader**: `@{room.get('leader')}` | "
        f"**Isolation**: `{room.get('isolation_mode', 'file-lock')}` | "
        f"**Topology**: `{room.get('routing', {}).get('topology', 'managed-mesh')}`"
    )
    lines.append(f"- **Workspace**: `{room.get('workspace')}`")
    if room.get("goal"):
        lines.append(f"- **Goal**: {room['goal']}")
    lines.append("")

    # Roster table
    lines.append("## Roster")
    lines.append("")
    lines.append("| Seat | Harness | Role | Cursor (`seq`) | Session | Isolation CWD | Specialty |")
    lines.append("| :--- | :--- | :--- | :---: | :--- | :--- | :--- |")
    seats: Dict[str, Dict[str, Any]] = room.get("seats", {})
    leader_handle = room.get("leader")
    for handle, seat in seats.items():
        badge = " **(Leader)**" if handle == leader_handle else ""
        sid = seat.get("session_id") or "-"
        if len(sid) > 12:
            sid = sid[:12] + "…"
        cwd = seat.get("cwd") or room.get("workspace", "-")
        if cwd == room.get("workspace"):
            cwd_disp = "`<workspace>`"
        else:
            cwd_disp = f"`{cwd}`"
        persona = (seat.get("persona") or "-").replace("|", "\\|")
        lines.append(
            f"| `@{handle}`{badge} | `{seat.get('harness')}` | `{seat.get('role')}` | "
            f"{seat.get('last_delivered_seq', 0)} | `{sid}` | {cwd_disp} | {persona} |"
        )
    lines.append("")

    # Issue summary metrics
    by_status: Dict[str, List[Dict[str, Any]]] = {
        "OPEN": [],
        "REOPENED": [],
        "CLAIMED": [],
        "IN_REVIEW": [],
        "CLOSED": [],
        "WONTFIX": [],
    }
    sorted_issues = sorted(
        issues,
        key=lambda x: (SEVERITY_ORDER.get(x.get("severity", "P2"), 9), x.get("id", "")),
    )
    for iss in sorted_issues:
        st = iss.get("status", "OPEN")
        by_status.setdefault(st, []).append(iss)

    lines.append("## JIRA Issue Board")
    lines.append("")
    lines.append(
        f"- **Open / Reopened**: {len(by_status['OPEN']) + len(by_status['REOPENED'])} | "
        f"**Claimed (In Progress)**: {len(by_status['CLAIMED'])} | "
        f"**In Review**: {len(by_status['IN_REVIEW'])} | "
        f"**Closed**: {len(by_status['CLOSED'])} | "
        f"**Won't Fix**: {len(by_status['WONTFIX'])}"
    )
    lines.append("")

    if not sorted_issues:
        lines.append("_No issues posted yet._")
        lines.append("")
    else:
        lines.append("| ID | Sev | Status | Title | Reporter | Assignee | Verifier | Files |")
        lines.append("| :--- | :---: | :---: | :--- | :--- | :--- | :--- | :--- |")
        for iss in sorted_issues:
            files_str = ", ".join(f"`{f}`" for f in iss.get("files", [])) or "-"
            rep = f"`@{iss['reporter']}`" if iss.get("reporter") else "-"
            asg = f"`@{iss['assignee']}`" if iss.get("assignee") else "-"
            ver = f"`@{iss['verifier']}`" if iss.get("verifier") else "-"
            t_clean = (iss.get("title") or "").replace("|", "\\|")
            lines.append(
                f"| `{iss['id']}` | **{iss.get('severity', 'P2')}** | `{iss.get('status')}` | "
                f"{t_clean} | {rep} | {asg} | {ver} | {files_str} |"
            )
        lines.append("")

        # Detailed cards for non-closed or recently verified issues
        lines.append("### Issue Details & Verification Evidence")
        lines.append("")
        for iss in sorted_issues:
            lines.append(
                f"#### `{iss['id']}` [{iss.get('severity', 'P2')}] [{iss.get('status')}] {iss.get('title')}"
            )
            meta_parts = [f"Kind: `{iss.get('kind', 'bug')}`", f"Reporter: `@{iss.get('reporter')}`"]
            if iss.get("assignee"):
                meta_parts.append(f"Assignee: `@{iss['assignee']}`")
            if iss.get("verifier"):
                meta_parts.append(f"Verifier: `@{iss['verifier']}`")
            if iss.get("files"):
                meta_parts.append("Files: " + ", ".join(f"`{f}`" for f in iss["files"]))
            lines.append("- " + " | ".join(meta_parts))
            if iss.get("description"):
                lines.append(f"- **Description**: {iss['description']}")
            if iss.get("evidence"):
                lines.append(f"- **Resolution Evidence**: {iss['evidence']}")
            if iss.get("close_note"):
                lines.append(f"- **Verification / Close Note**: {iss['close_note']}")
            if iss.get("reopen_reason"):
                lines.append(f"- **Reopen Reason**: {iss['reopen_reason']}")
            lines.append("")

    # Active file locks
    locks = compute_active_locks(issues)
    if room.get("isolation_mode", "file-lock") == "file-lock":
        lines.append("## Active File Mutex Locks")
        lines.append("")
        if not locks:
            lines.append("_No active file locks._")
        else:
            lines.append("| Locked File | Held By | Issue |")
            lines.append("| :--- | :--- | :--- |")
            for fpath, info in sorted(locks.items()):
                lines.append(f"| `{fpath}` | `@{info['assignee']}` | `{info['issue_id']}` |")
        lines.append("")

    # Recent group chat messages
    lines.append("## Internal Group Chat Timeline (Latest 25)")
    lines.append("")
    tail = messages[-25:]
    if not tail:
        lines.append("_No messages yet._")
    else:
        for msg in tail:
            seq = msg.get("seq")
            sender = msg.get("sender")
            role = msg.get("sender_role", "")
            ts = msg.get("ts", "")[:19].replace("T", " ")
            text = (msg.get("text") or "").strip()
            snippet = text if len(text) <= 500 else text[:500] + " …"
            lines.append(f"- **`#{seq}`** `{ts}` **`@{sender}`** (`{role}`): {snippet}")
    lines.append("")
    return "\n".join(lines)


def render_board_html(
    room: Dict[str, Any],
    issues: List[Dict[str, Any]],
    messages: List[Dict[str, Any]],
) -> str:
    """Render a standalone interactive dark/light HTML Kanban + Group Chat view."""
    payload = {
        "room": room,
        "issues": issues,
        "messages": messages,
        "locks": compute_active_locks(issues),
    }
    json_str = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(room.get("title") or room.get("room_id", "War Room"))
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title} — Agent War Room</title>
<style>
  :root {{
    --bg: #0f1117;
    --panel: #171a23;
    --card: #1f2430;
    --border: #2c3344;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #58a6ff;
    --p0: #ff6b6b;
    --p1: #f59f00;
    --p2: #4dabf7;
    --p3: #69db7c;
    --ok: #2ea043;
    --warn: #d29922;
  }}
  @media (prefers-color-scheme: light) {{
    :root {{
      --bg: #f6f8fa;
      --panel: #ffffff;
      --card: #ffffff;
      --border: #d0d7de;
      --text: #1f2328;
      --muted: #59636e;
      --accent: #0969da;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 20px 24px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5;
  }}
  header {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px;
  }}
  h1 {{ margin: 0; font-size: 20px; }}
  .meta {{ font-size: 13px; color: var(--muted); display: flex; gap: 14px; flex-wrap: wrap; }}
  .pill {{
    display: inline-block; padding: 2px 8px; border-radius: 999px;
    font-size: 12px; font-weight: 600; border: 1px solid var(--border); background: var(--card);
  }}
  .pill.leader {{ border-color: var(--accent); color: var(--accent); }}
  .roster {{
    display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 18px;
  }}
  .seat-card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 14px; min-width: 210px; flex: 1;
  }}
  .seat-card .name {{ font-weight: 700; font-size: 14px; }}
  .seat-card .sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
  .layout {{
    display: grid; grid-template-columns: 1.55fr 1fr; gap: 18px; align-items: start;
  }}
  @media (max-width: 1100px) {{ .layout {{ grid-template-columns: 1fr; }} }}
  .kanban {{
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px;
  }}
  @media (max-width: 800px) {{ .kanban {{ grid-template-columns: 1fr 1fr; }} }}
  .col {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 12px; min-height: 260px;
  }}
  .col h3 {{
    margin: 0 0 10px 0; font-size: 13px; text-transform: uppercase; letter-spacing: 0.04em;
    color: var(--muted); display: flex; justify-content: space-between;
  }}
  .issue {{
    background: var(--card); border: 1px solid var(--border); border-radius: 8px;
    padding: 10px; margin-bottom: 10px; font-size: 13px;
  }}
  .issue-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
  .sev {{ font-weight: 700; font-size: 11px; padding: 1px 6px; border-radius: 4px; color: #fff; }}
  .sev.P0 {{ background: var(--p0); }}
  .sev.P1 {{ background: var(--p1); }}
  .sev.P2 {{ background: var(--p2); color: #081018; }}
  .sev.P3 {{ background: var(--p3); color: #081018; }}
  .issue-title {{ font-weight: 600; margin-bottom: 6px; }}
  .issue-meta {{ font-size: 11.5px; color: var(--muted); }}
  .files {{ margin-top: 6px; display: flex; flex-wrap: wrap; gap: 4px; }}
  .file-tag {{
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px;
    padding: 1px 6px; border-radius: 4px; background: rgba(88,166,255,0.13); color: var(--accent);
  }}
  details {{ margin-top: 6px; font-size: 12px; color: var(--muted); }}
  details summary {{ cursor: pointer; color: var(--accent); }}
  .chat-panel {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px; max-height: 760px; overflow-y: auto;
  }}
  .chat-panel h3 {{ margin: 0 0 12px 0; font-size: 14px; }}
  .msg {{
    border-bottom: 1px solid var(--border); padding: 10px 0; font-size: 13px;
  }}
  .msg:last-child {{ border-bottom: none; }}
  .msg-head {{ display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 4px; }}
  .msg-sender {{ font-weight: 700; color: var(--text); }}
  .msg-body {{ white-space: pre-wrap; word-break: break-word; }}
</style>
</head>
<body>
<header>
  <div>
    <h1 id="title"></h1>
    <div class="meta" id="meta"></div>
  </div>
  <div id="locks-bar" class="meta"></div>
</header>
<section class="roster" id="roster"></section>
<main class="layout">
  <section class="kanban" id="kanban"></section>
  <aside class="chat-panel">
    <h3>Internal Agent Group Chat</h3>
    <div id="chat"></div>
  </aside>
</main>
<script>
const DATA = {json_str};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));

document.getElementById("title").textContent = (DATA.room.title || DATA.room.room_id) + " — Multi-Agent JIRA & Group Chat";
document.getElementById("meta").innerHTML = `
  <span>Room: <code>${{esc(DATA.room.room_id)}}</code></span>
  <span class="pill leader">Leader: @${{esc(DATA.room.leader)}}</span>
  <span class="pill">Isolation: ${{esc(DATA.room.isolation_mode)}}</span>
  <span class="pill">Topology: ${{esc(DATA.room.routing?.topology || "managed-mesh")}}</span>
`;

const lockEntries = Object.entries(DATA.locks || {{}});
document.getElementById("locks-bar").innerHTML = lockEntries.length
  ? lockEntries.map(([f, info]) => `<span class="pill">🔒 ${{esc(f)}} → @${{esc(info.assignee)}} (${{esc(info.issue_id)}})</span>`).join("")
  : `<span class="pill">🔓 No active file locks</span>`;

const rosterEl = document.getElementById("roster");
rosterEl.innerHTML = Object.entries(DATA.room.seats || {{}}).map(([h, s]) => `
  <div class="seat-card">
    <div class="name">@${{esc(h)}} ${{h === DATA.room.leader ? '<span class="pill leader">Leader</span>' : ''}}</div>
    <div class="sub">Harness: <code>${{esc(s.harness)}}</code> · Role: <code>${{esc(s.role)}}</code> · Seq: ${{s.last_delivered_seq || 0}}</div>
    <div class="sub">${{esc(s.persona || "")}}</div>
  </div>
`).join("");

const cols = [
  {{ key: "OPEN", label: "Open / Reopened", match: ["OPEN", "REOPENED"] }},
  {{ key: "CLAIMED", label: "Claimed", match: ["CLAIMED"] }},
  {{ key: "IN_REVIEW", label: "In Review", match: ["IN_REVIEW"] }},
  {{ key: "CLOSED", label: "Closed / Won't Fix", match: ["CLOSED", "WONTFIX"] }},
];
document.getElementById("kanban").innerHTML = cols.map(col => {{
  const list = (DATA.issues || []).filter(i => col.match.includes(i.status));
  return `<div class="col">
    <h3><span>${{esc(col.label)}}</span><span>${{list.length}}</span></h3>
    ${{list.map(i => `
      <div class="issue">
        <div class="issue-top">
          <code>${{esc(i.id)}}</code>
          <span class="sev ${{esc(i.severity || 'P2')}}">${{esc(i.severity || 'P2')}}</span>
        </div>
        <div class="issue-title">${{esc(i.title)}}</div>
        <div class="issue-meta">
          Status: <b>${{esc(i.status)}}</b> · From: @${{esc(i.reporter)}}
          ${{i.assignee ? ` · Owner: @${{esc(i.assignee)}}` : ''}}
          ${{i.verifier ? ` · Verified: @${{esc(i.verifier)}}` : ''}}
        </div>
        ${{(i.files && i.files.length) ? `<div class="files">${{i.files.map(f => `<span class="file-tag">${{esc(f)}}</span>`).join("")}}</div>` : ''}}
        <details>
          <summary>Details & Evidence</summary>
          <div>${{esc(i.description || "")}}</div>
          ${{i.evidence ? `<div style="margin-top:4px;color:var(--text)"><b>Evidence:</b> ${{esc(i.evidence)}}</div>` : ''}}
          ${{i.close_note ? `<div style="margin-top:4px"><b>Verify Note:</b> ${{esc(i.close_note)}}</div>` : ''}}
          ${{i.reopen_reason ? `<div style="margin-top:4px;color:var(--p0)"><b>Reopen:</b> ${{esc(i.reopen_reason)}}</div>` : ''}}
        </details>
      </div>
    `).join("")}}
  </div>`;
}}).join("");

document.getElementById("chat").innerHTML = (DATA.messages || []).slice().reverse().map(m => `
  <div class="msg">
    <div class="msg-head">
      <span><span class="msg-sender">#${{m.seq}} @${{esc(m.sender)}}</span> (${{esc(m.sender_role || m.kind)}})</span>
      <span>${{esc((m.ts || "").slice(11, 19))}}</span>
    </div>
    <div class="msg-body">${{esc(m.text)}}</div>
  </div>
`).join("");
</script>
</body>
</html>
"""
