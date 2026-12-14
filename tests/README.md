# Regression Test Suite

Run from the repository root. The Python backend uses **only the Python 3.9+ standard library** (zero third-party packages). Frontend DOM/Markdown/XSS tests use Node.js 18+ (`node --test`) and `jsdom`.

```bash
# 1. Backend concurrency, per-seat flock, <room_op> boundary recovery & timeout session retention
python3 -B tests/test_backend.py -v

# 2. End-to-end RBAC, file mutex locks, 4-eyes close, code-masked @mentions & Git worktree isolation
python3 -B tests/test_e2e_workflow.py -v

# 3. Web UI keyed SSE updates, hidden-pane scroll state machine, single-pass Markdown & XSS guards
node --test tests/web.cjs
```

*(If `jsdom` is installed in a custom directory outside `./node_modules`, set `NODE_PATH=/path/to/node_modules`.)*
