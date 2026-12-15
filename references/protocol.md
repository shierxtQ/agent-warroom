# Agent War Room — Protocol & CLI Reference

## 1. JIRA Issue State Machine & RBAC

```text
          ┌───────────────┐
          │     OPEN      │◄──────────────┐
          └───────┬───────┘               │ (unclaim)
                  │ claim (worker/leader) │
                  │ [acquires file lock]  │
                  ▼                       │
          ┌───────────────┐───────────────┘
   ┌─────►│    CLAIMED    │
   │      └───────┬───────┘
   │              │ resolve --evidence "..." (worker/leader)
   │              │ [releases file lock, auto-nudges reviewer]
   │              ▼
   │      ┌───────────────┐
   │      │   IN_REVIEW   │
   │      └───┬───────┬───┘
   │   reopen │       │ close (4-eyes: reviewer / reporter / leader != assignee)
   │          ▼       ▼
   │  ┌──────────┐ ┌────────┐   ┌─────────┐
   └──┤ REOPENED │ │ CLOSED │   │ WONTFIX │ (leader arbitration only)
      └──────────┘ └────────┘   └─────────┘
```

### Role Matrix

| Action | `reviewer` (Read-Only Sandbox) | `worker` (Read-Write Sandbox) | `leader` |
| :--- | :---: | :---: | :---: |
| Inspect workspace & run read-only checks | Yes | Yes | Yes |
| Edit workspace files | **Blocked by CLI sandbox** | Yes (must `claim` first) | Yes |
| `issue create` / `issue comment` | Yes | Yes | Yes |
| `issue claim` / `issue unclaim` / `issue resolve` | No | Yes | Yes |
| `issue close` (Verify fix) | Yes | Only if `assignee != self` | Yes |
| `issue reopen` | Yes | Yes | Yes |
| `issue wontfix` / `leader_report` | No | No | Yes |

---

## 2. Dual-Channel JIRA Operations (`<room_op>` & CLI)

External CLI agents (`claude`, `codex`, `agy`) can mutate the JIRA board either by emitting `<room_op>{...}</room_op>` JSON blocks in their reply (works even inside macOS Seatbelt `-s read-only` sandboxes!) or by calling `roomctl.py` in shell:

### `<room_op>` Schemas

```xml
<room_op>{"op": "issue_create", "title": "Off-by-one in step boundary", "severity": "P1", "kind": "bug", "files": ["src/engine.py"], "description": "Line 142 uses < instead of <="}</room_op>
<room_op>{"op": "issue_claim", "id": "ISS-001"}</room_op>
<room_op>{"op": "issue_unclaim", "id": "ISS-001", "reason": "Blocked on schema decision"}</room_op>
<room_op>{"op": "issue_resolve", "id": "ISS-001", "evidence": "Updated boundary check and ran pytest tests/test_engine.py (12/12 passed)", "reviewer": "claude"}</room_op>
<room_op>{"op": "issue_close", "id": "ISS-001", "note": "Verified diff and edge case"}</room_op>
<room_op>{"op": "issue_reopen", "id": "ISS-001", "reason": "Empty list input raises IndexError"}</room_op>
<room_op>{"op": "issue_comment", "id": "ISS-001", "text": "Confirmed reproducible on Python 3.12"}</room_op>
<room_op>{"op": "issue_wontfix", "id": "ISS-001", "reason": "Intentional design constraint"}</room_op>
<room_op>{"op": "leader_report", "summary": "All 4 issues resolved and verified..."}</room_op>
```

### Direct CLI Equivalents

```bash
ROOMCTL="$HOME/.agents/skills/agent-warroom/scripts/roomctl.py"

python3 "$ROOMCTL" --room "$ROOM_DIR" issue create --as claude --title "..." --severity P1 --kind logic --files "a.py,b.py" --desc "..."
python3 "$ROOMCTL" --room "$ROOM_DIR" issue claim ISS-001 --as codex
python3 "$ROOMCTL" --room "$ROOM_DIR" issue resolve ISS-001 --as codex --evidence "pytest passed" --reviewer claude
python3 "$ROOMCTL" --room "$ROOM_DIR" issue close ISS-001 --as claude --note "LGTM"
python3 "$ROOMCTL" --room "$ROOM_DIR" issue reopen ISS-001 --as claude --reason "Missing null guard"
python3 "$ROOMCTL" --room "$ROOM_DIR" issue wontfix ISS-001 --as agy --reason "Out of scope"
python3 "$ROOMCTL" --room "$ROOM_DIR" issue list --status OPEN,REOPENED,CLAIMED,IN_REVIEW
```

---

## 3. Routing Topologies & Loop Guardrails

- **`managed-mesh` (default)**:
  - Leader can `@mention` any seat (or `@all`).
  - Reviewers and Workers can `@mention` each other directly for `OPEN -> CLAIMED -> IN_REVIEW -> CLOSED` handoffs without waking the Leader on every intermediate hop.
  - **Auto Fan-in to Leader**: Whenever the last active worker/reviewer finishes a turn without `@mention`ing another peer, `roomctl` automatically wakes `--leader` so the room never stalls.
- **`strict-hub`**:
  - Matches strict hub-and-spoke Leader Mode: non-leader replies can **only** wake `--leader`. All cross-agent delegation flows strictly through the Leader.
- **Mention Masking & Silence**:
  - `@handle` inside fenced code blocks or inline backticks (`` `@codex` ``) is masked and never wakes anyone.
  - Returning `[[NO_REPLY]]` suppresses posting and advances `last_delivered_seq` (zero wasted hops). Appending `[[NO_REPLY]]` to a note posts the note without triggering downstream relays.
  - `--max-hops` (default `8`) trips a circuit breaker (`relay_paused = true`) if agents debate past the hop budget, handing control back to the Leader/user.

---

## 4. Git Worktree Mode (`--isolation worktree`)

When multiple `worker` seats need to edit overlapping files concurrently inside a Git repository:

1. Pass `--isolation worktree` to `roomctl init`. Each non-`host` `worker` gets an isolated checkout at `<room_dir>/worktrees/<seat>` on branch `warroom/<room_id>/<seat>` (non-Git directories automatically fall back to `file-lock`).
2. After workers commit or leave verified changes in their worktrees, the Leader inspects and integrates them:
   ```bash
   python3 "$ROOMCTL" --room "$ROOM_DIR" worktree status
   python3 "$ROOMCTL" --room "$ROOM_DIR" worktree diff --seat codex-worker1
   # Commit inside worktree & merge into main workspace once verified:
   git -C "$ROOM_DIR/worktrees/codex-worker1" add -A && git -C "$ROOM_DIR/worktrees/codex-worker1" commit -m "Fix ISS-001"
   git -C "/path/to/project" merge --no-ff "warroom/$ROOM_ID/codex-worker1"
   # Clean up worktrees when the war room finishes:
   python3 "$ROOMCTL" --room "$ROOM_DIR" worktree cleanup
   ```

---

## 5. Multi-Role Roster Templates

- **Paper / Proposal Review & Polish**:
  - `agy:host:leader` (Synthesizer & final author)
  - `claude-sci:claude:reviewer` (Scientific claims, math proofs, related work auditor)
  - `codex-fmt:codex:reviewer` (Data consistency, figure/table cross-reference & script auditor)
  - `codex-ed:codex:worker` (Script & plot fixer claiming concrete `ISS-*` items)
- **Autonomous External Tech Lead (e.g. Codex leads Claude & AGY)**:
  - `codex:codex:leader`
  - `claude:claude:reviewer`
  - `agy:agy:worker`
  - Kick off with `roomctl post --as human -m "@codex 请统筹本轮重构..."`, run `roomctl loop --max-hops 10`, then present `roomctl report` to the user.

---

## 6. Maintainer-Grade Review & Anti-AI-Smell Checklist

Before emitting `issue_resolve` (as `worker`) or `issue_close` (as `reviewer` / `leader`), verify all five gates:

1. **Timeless Code & Tests**: No `ISS-xxx` prefixes, prompt/review-turn narration, or conversational `# ...!` notes in source files, docstrings, or test titles.
2. **Deterministic Resource Cleanup**: Child processes, file locks, temporary files, and pipes/sockets are reaped across normal, timeout, and exception paths.
3. **Narrow Exception Handling**: Catch specific expected exception types and log unexpected failures via structured `logging` rather than silent `except Exception: pass`.
4. **Minimal Scope & Contract Stability**: No speculative abstractions, dead shims, or silent schema/CLI changes outside the claimed issue's declared `files` and scope.
5. **Linter & Test Evidence**: Project linters, formatters, and regression tests pass, with exact commands recorded in `evidence`.
