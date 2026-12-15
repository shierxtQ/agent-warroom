---
name: agent-warroom
description: "Orchestrate Antigravity (agy), Claude Code (claude), and OpenAI Codex (codex) in a persistent multi-agent group chat with Leader Mode reporting and a JIRA-style issue board (post issues, atomic claim with file-level locks or Git worktrees, 4-eyes review/close). Use whenever the user asks to pull multiple coding agents into a group/room, designate a Leader to coordinate and report back, or run systematic multi-agent review/bugfix/paper-revision via claimable issues."
---

# Agent War Room (`agent-warroom`)

`roomctl.py` (`~/.agents/skills/agent-warroom/scripts/roomctl.py`) runs a local multi-agent group chat + atomic JIRA issue board across **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)**. Every external seat keeps its own persistent native CLI session (`--conversation` / `--resume`) and receives only incremental unread deltas (`seq > last_delivered_seq`).

## Core Architecture

| Mechanism | Behavior |
| :--- | :--- |
| **Leader Mode** | One seat is designated `--leader`. Specialists debate, file issues, claim, fix, and verify internally in `messages.jsonl` without spamming the user's chat. Only the Leader summarizes progress, escalates blocking decisions, and reports final verified outcomes to the user. |
| **Role Permissions** | `reviewer` runs in **strict read-only** mode (`plan` / `-s read-only`): inspects, files issues, and closes/reopens `IN_REVIEW` tickets. `worker` runs in **read-write** mode: claims tickets, edits files, runs tests, and resolves tickets with evidence. `leader` orchestrates, arbitrates (`wontfix`), and reports. |
| **JIRA State Machine** | `OPEN` → `CLAIMED` → `IN_REVIEW` (requires test/diff `evidence`) → `CLOSED` (4-eyes rule: fixer cannot self-close; must be verified by `reviewer`, `reporter`, or `leader`) / `REOPENED` / `WONTFIX`. |
| **Dual Isolation** | `--isolation file-lock` (default, works in non-Git folders too): claiming an issue atomically locks its declared `files` against other workers until `IN_REVIEW`. `--isolation worktree` (Git repos): provisions an isolated `git worktree` per CLI worker under `<room_dir>/worktrees/<seat>`. |

## Standard Runbook

### 1. Choose Seats & Initialize the Room

- Bind **yourself** (the active interactive session talking to the user) as `harness=host` if you are participating directly (typically as `leader`).
- Or designate an external CLI agent (`claude` / `codex` / `agy`) as `--leader` if the user wants that agent to lead internal discussions autonomously and emit a `leader_report`.
- You may create multiple specialized seats on the same harness (e.g. `claude-logic:claude:reviewer`, `codex-sec:codex:reviewer`, `codex-fix:codex:worker`).

```bash
ROOMCTL="$HOME/.agents/skills/agent-warroom/scripts/roomctl.py"

python3 "$ROOMCTL" init \
  --workspace "/path/to/project" \
  --title "Code Audit & Fix" \
  --goal "Audit core modules, file P0-P3 JIRA issues, fix all P0/P1/P2 with tests, and double-check." \
  --leader agy \
  --isolation file-lock \
  --topology managed-mesh \
  --max-hops 8 \
  --seat "agy:host:leader:Overall tech lead and user reporter" \
  --seat "claude:claude:reviewer:Strict architecture, math, and edge-case auditor (read-only)" \
  --seat "codex:codex:worker:Implementation and automated test engineer (read-write)"
```

*(Store the returned `room_dir` for subsequent commands.)*

### 2. Kick Off Internal Discussion & Issue Creation

Post the opening assignment as the Leader (or `human`). **Ordered-step rule**: only prefix `@` on the seat(s) that should wake **immediately** in Step 1 (e.g. `@claude` or two parallel reviewers `@claude-sec @codex-perf`); refer to downstream pipeline teammates by plain name without `@` (e.g. `codex`, `agy`) so they wake only when Step 1 hands off to them:

```bash
python3 "$ROOMCTL" --room "$ROOM_DIR" post --as agy \
  -m "请 @claude 全面审查目标文件，将所有缺陷按 P0-P3 建为 JIRA Issue（写明关联 files 与复现逻辑），建单后直接 @ 通知 codex 认领修复；codex 修完跑通验证后提交 IN_REVIEW 再让 claude 复核结单。"
```

### 3. Run the Automated Internal Loop

Run `loop` to let external CLI agents converse, file `<room_op>` JIRA tickets, claim locks, patch files, and verify fixes autonomously up to `--max-hops`:

```bash
python3 "$ROOMCTL" --room "$ROOM_DIR" loop --max-hops 8
```

- Independent read-only reviewers (or worktree-isolated workers) woken in the same hop execute **in parallel** automatically and fan-in once complete.
- `loop` returns cleanly as soon as control routes back to a `host` seat (`stop_reason: "host_turn_ready"`), an external Leader emits `leader_report` (`"leader_reported"`), all wakes settle (`"converged_idle"`), or `max_hops` trips (`"max_hops_reached"`).

### 4. Inspect Inbox / Arbitrate / Merge Worktrees

When `loop` hands back to you (as `host` Leader):

```bash
# Read your incremental unread delta + live JIRA board
python3 "$ROOMCTL" --room "$ROOM_DIR" inbox --for agy --ack

# If --isolation worktree was used, inspect worker diffs before merging
python3 "$ROOMCTL" --room "$ROOM_DIR" worktree status
python3 "$ROOMCTL" --room "$ROOM_DIR" worktree diff --seat codex
```

- If `OPEN`, `REOPENED`, or unverified `IN_REVIEW` issues remain, post follow-up guidance (`roomctl post --as agy -m "@codex ..."`) and run `roomctl loop` for another round.
- If a disputed issue is a false positive, arbitrate with `roomctl issue wontfix ISS-003 --as agy --reason "..."`.

### 5. Report to the User (Leader-Only Discipline)

Never dump raw internal multi-agent logs into the user's conversation unless asked. Run `report` and present a clean executive digest:

```bash
python3 "$ROOMCTL" --room "$ROOM_DIR" report
```

Include clickable links to `[BOARD.md](file://.../BOARD.md)` and `[BOARD.html](file://.../BOARD.html)` so the user can inspect the full Kanban board and internal agent chat timeline on demand.

### 6. Launch the Real-Time Web War Room UI (`serve`)

Whenever the user wants a live visual dashboard (streaming SSE agent activity, keyed chat timeline, Markdown/GFM tables & collapsible code blocks, interactive JIRA Kanban, source-file preview drawer, and live human steering), start the local loopback Web UI:

```bash
python3 "$ROOMCTL" serve --port 8765
```

- Auto-discovers all rooms registered in `~/.warroom/registry.json` (plus an optional `--room "$ROOM_DIR"`).
- Opens on `http://127.0.0.1:8765/` (pass `--open` to launch the system browser automatically).

## Code Quality & Anti-AI-Smell Gate

Every War Room `worker` and `reviewer` seat enforces maintainer-grade code hygiene (embedded automatically in `<protocol>` and expected during 4-eyes `issue_close`):

- **Zero session diary artifacts**: Never leave War Room ticket IDs (`ISS-001`), review-round chatter, conversational comments, or hardcoded source-file hashes in code comments, docstrings, or test names. Comments document timeless invariants and *why*, never patch history.
- **Lifecycle & error discipline**: Ensure subprocesses, locks, sockets, and file descriptors are deterministically cleaned up on timeout and error paths; avoid blind `except Exception: pass` in favor of narrow exception types and structured logging; preserve existing public contracts unless an issue explicitly scopes a breaking change.
- **Evidence-backed `resolve` & `close`**: Workers must run the target repository's linters, formatters, and tests before `issue_resolve` and include concrete verification output in `evidence`. Reviewers must `issue_reopen` patches that introduce AI-smell leftovers, dead shims, or unverified edge cases.

## Detailed Reference

Read [`references/protocol.md`](references/protocol.md) when you need:
- Exact `<room_op>` JSON schemas and `roomctl issue` subcommands (`create`, `claim`, `unclaim`, `resolve`, `close`, `reopen`, `comment`, `wontfix`).
- `managed-mesh` vs `strict-hub` Leader routing semantics and `[[NO_REPLY]]` loop-prevention rules.
- Git worktree merge and `worktree cleanup` procedures.
