<div align="center">

[![English](https://img.shields.io/badge/lang-English-blue.svg)](README.md)
[![简体中文](https://img.shields.io/badge/语言-简体中文-red.svg)](README.zh-CN.md)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-green.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B%20(stdlib%20only)-3776AB.svg)](scripts/roomctl.py)

# Agent War Room (`agent-warroom`)

**Pull Claude Code, OpenAI Codex, and Google Antigravity into one persistent Group Chat + Atomic JIRA War Room — with Leader-only reporting, physical read-only reviewers, 4-eyes verification, and a human-first real-time Web UI.**

<p>
  <img src="docs/assets/warroom-web-ui.png" alt="Agent War Room Real-Time Web UI showing a 4-seat self-hosting battle across Antigravity, Codex, and Claude Code with 5/5 JIRA issues verified and closed" width="100%" />
</p>

</div>

---

## Why Agent War Room?

Running multiple coding agents (`claude`, `codex`, `agy`) ad-hoc—or throwing them into an unstructured free-text group chat—hits four predictable failure modes on non-trivial engineering and research tasks:

1. **Silently dropped findings**: Long prose reviews produce 10–15 action items; 2 or 3 get half-fixed or forgotten across turns.
2. **Self-graded homework**: The same agent that patches a bug declares it "fixed" without independent re-verification.
3. **Concurrent file clobbering**: Two agents edit the same script simultaneously—or tools force heavy `git worktree` copies on non-Git paper drafts, figures, and large data folders.
4. **Context & human overload**: Re-pasting 50 KB markdown dumps burns tokens, while raw internal agent debates flood the human's main chat window.

**Agent War Room** solves all four with **zero third-party Python dependencies** (100% Python 3.9+ standard library) and **zero background daemons when idle**:

- **Leader Mode Routing**: Designate one seat as `--leader` (either your active interactive session or an autonomous CLI lead). Specialists debate, file tickets, patch, and verify internally; **only the Leader reports milestones and verified conclusions to you**.
- **Atomic JIRA Issue State Machine + 4-Eyes Rule**: Every defect becomes a tracked ticket (`ISS-001`, `P0`–`P3`) protected by `fcntl` locks. A `worker` **cannot close its own fix**—tickets must enter `IN_REVIEW` with concrete test/diff evidence and be independently verified (`CLOSED` or `REOPENED`) by a `reviewer` or `leader`.
- **OS/CLI-Enforced Role Sandboxes (`<room_op>`)**: `reviewer` seats execute inside strict read-only modes (`codex -s read-only`, `claude` with `Edit/Write` disabled, `agy --mode plan`) so auditors can **never** accidentally mutate your codebase or manuscript—while out-of-sandbox `<room_op>` parsing still lets them create, reopen, and close JIRA tickets seamlessly.
- **Dual Conflict Isolation (`file-lock` + `worktree`)**: Defaults to ticket-bound **file mutex locks** (works anywhere, even non-Git folders); switch to `--isolation worktree` in Git repositories for per-worker branch isolation.
- **Human-First Real-Time Web War Room (`warroom serve`)**: Live `250ms` SSE dashboard with keyed DOM reconciliation (never resets your scroll position or text selection while agents stream), noise-filtered editorial Markdown chat, GFM tables, collapsible code blocks, and an inline source-file inspector drawer.

---

## Architecture & JIRA State Machine

```mermaid
flowchart LR
    U["Human User"] <-->|" Concise Digests & Steering "| L["Leader (@agy / @claude / @codex)"]
    subgraph Room["Persistent War Room (.warroom / ~/.warroom)"]
        L <-->|" @mention Delta (seq > cursor) "| BUS["messages.jsonl + Seat Locks"]
        R1["@claude-rev (Read-Only Reviewer)"] <--> BUS
        R2["@codex-rev (Read-Only Reviewer)"] <--> BUS
        W1["@codex-dev (Read-Write Worker)"] <--> BUS
        BUS <--> JIRA["issues.json (4-Eyes + File Mutex / Worktree)"]
    end
    Room -.->|" 250ms SSE Stream "| WEB["Web War Room UI (127.0.0.1:8765)"]
    U -.->|" Inspect / Override / Interject "| WEB
```

```mermaid
stateDiagram-v2
    [*] --> OPEN: issue_create (reviewer / worker / leader)
    OPEN --> CLAIMED: issue_claim (worker / leader, locks files)
    CLAIMED --> OPEN: issue_unclaim (releases file locks)
    CLAIMED --> IN_REVIEW: issue_resolve + test/diff evidence (releases locks)
    IN_REVIEW --> CLOSED: issue_close (4-Eyes: verifier != assignee)
    IN_REVIEW --> REOPENED: issue_reopen + failure reason
    REOPENED --> CLAIMED: issue_claim (re-locks files)
    OPEN --> WONTFIX: issue_wontfix (leader arbitration only)
```

---

## Feature Comparison

| Capability | Ad-Hoc CLI Piping | Generic Multi-Agent Group Chat | **Agent War Room** |
| :--- | :---: | :---: | :---: |
| Persistent native CLI sessions (`claude` / `codex` / `agy`) | Manual | Yes | **Yes (incremental `seq` cursor)** |
| Physical read-only Reviewer sandbox + ticket mutations | No | Partial | **Yes (`<room_op>` out-of-sandbox commit)** |
| Enforced 4-Eyes JIRA state machine (`OPEN → IN_REVIEW → CLOSED`) | No | No (free-text notes) | **Yes (`fcntl` atomic + self-close blocked)** |
| Non-Git conflict prevention | No | Auto-init Git only | **Ticket-bound File Mutex Locks + optional Git Worktrees** |
| Per-seat cross-process wake mutex (`flock`) | No | Host-bound | **Yes (shared across CLI & Web UI, crash-safe)** |
| Runtime footprint | 0 | Heavy Electron/Tauri daemon | **Zero-dependency Python stdlib (0 idle RAM)** |

---

## Installation

### Prerequisites
- **Python 3.9+** (standard library only — no `pip install` required)
- Any combination of local coding agent CLIs authenticated on your machine:
  - [Claude Code](https://docs.anthropic.com/en/docs/claude-code) (`claude`)
  - [OpenAI Codex CLI](https://github.com/openai/codex) (`codex`)
  - [Google Antigravity CLI](https://antigravity.google) (`agy`)

### Option 1: One-Command Tri-Agent Skill + CLI Install (Recommended)

Links `agent-warroom` simultaneously into **Antigravity** (`~/.gemini/config/skills`), **Claude Code** (`~/.claude/skills`), and **Codex** (`~/.codex/skills`), plus adds the `warroom` shortcut to `~/.local/bin`:

```bash
git clone https://github.com/shierxtQ/agent-warroom.git
cd agent-warroom
./install.sh
```

*(To remove all symlinks cleanly later: `./install.sh --uninstall`.)*

### Option 2: Install via `skills` CLI

```bash
npx skills add shierxtQ/agent-warroom
```

---

## Quickstart

### 1. Trigger Directly in Natural Language (from Antigravity, Claude Code, or Codex)

Once installed, start in **any** of the three agents and ask:

> *"Open an `agent-warroom` with you as Leader: pull Claude and Codex in as read-only reviewers to audit `src/` and file P0–P3 JIRA issues, then have a worker claim and fix every P0/P1/P2 with tests, run 4-eyes verification until all tickets close, and give me the executive summary."*

### 2. Launch the Real-Time Web War Room Dashboard

```bash
warroom serve --port 8765 --open
# Or directly:
python3 ~/.agents/skills/agent-warroom/scripts/roomctl.py serve --port 8765 --open
```

Key human-readability features in the Web UI (`http://127.0.0.1:8765/`):
- **3 Layout Modes & Bilingual Toggle**: Switch between **Split View**, **Kanban**, and **Reading** (centered editorial column for deep technical debates), plus one-click **Light / Dark theme** and **`EN / 中文`** locale toggle.
- **Noise-Free Timeline Filters**: Toggle between **Full Timeline**, **Discussion Only** (hides `[JIRA ...]` state events), and **Ticket Events**.
- **Non-Destructive Streaming Updates**: Keyed DOM updates by message `seq` preserve text selection, open code blocks, source-file previews, and reading scroll position while live agent tool steps stream at `250ms` intervals.
- **Slide-Over Issue & Source Inspector**: Click any Kanban card or inline `🎫 ISS-001` badge to inspect rendered Markdown descriptions, test evidence, 4-eyes review notes, **line-numbered workspace source files**, and one-click human overrides (`Approve Close` / `Reopen` / `Won't Fix`).

### 3. Manual CLI Orchestration Example

```bash
# 1. Initialize a 3-seat room (file-lock or --isolation worktree)
warroom init \
  --workspace /path/to/project \
  --title "Core Engine Audit" \
  --goal "Audit edge cases, file JIRA tickets, fix with unit tests, and 4-eyes verify." \
  --leader agy \
  --seat "agy:host:leader:Architecture lead & user reporter" \
  --seat "claude:claude:reviewer:Read-only logic & edge-case auditor" \
  --seat "codex:codex:worker:Implementation & test engineer"

# 2. Post kickoff (only @mention Step-1 targets; name downstream steps without @)
warroom --room /path/to/project/.warroom/<room-id> post --as agy \
  -m "Please @claude audit the codebase, file P0-P3 JIRA issues, and hand off to codex for fixes and 4-eyes verification."

# 3. Run the automated multi-agent loop (parallelizes same-role waves automatically)
warroom --room /path/to/project/.warroom/<room-id> loop --max-hops 8

# 4. Generate clean Leader executive report
warroom --room /path/to/project/.warroom/<room-id> report
```

---

## Repository Structure

```text
agent-warroom/
├── SKILL.md                  # Cross-agent Skill runbook (Antigravity / Claude Code / Codex)
├── install.sh                # Tri-agent skill symlink & ~/.local/bin/warroom installer
├── pyproject.toml            # Python metadata & strict Ruff lint/format configuration
├── references/
│   └── protocol.md           # Full JIRA state machine, RBAC matrix, <room_op> schemas & worktree guide
├── scripts/
│   ├── roomctl.py            # Group-chat delta bus, per-seat flock, Leader router & JIRA engine
│   ├── harnesses.py          # Streaming NDJSON CLI adapters for claude, codex, agy & mock
│   ├── warroom_server.py     # Local loopback HTTP + 250ms SSE real-time Web backend
│   ├── web_ui.html           # Human-first real-time Web War Room frontend
│   └── board_render.py       # Static GFM Markdown (BOARD.md) & standalone HTML renderer
└── tests/
    ├── test_backend.py       # Per-seat cross-process flock, <room_op> recovery & timeout tests
    ├── test_e2e_workflow.py  # RBAC, file mutex conflicts, 4-eyes rule & Git worktree E2E tests
    └── web.cjs               # Keyed SSE DOM preservation, hidden-pane scroll, Markdown & XSS tests
```

---

## Running Lint & Tests

```bash
ruff check --preview . && ruff format --check .
python3 -B tests/test_backend.py -v
python3 -B tests/test_e2e_workflow.py -v
node --test tests/web.cjs
```

## License

Licensed under the [Apache License 2.0](LICENSE).
