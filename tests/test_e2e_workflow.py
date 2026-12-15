# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests for group chat routing, RBAC, file mutex locks, 4-eyes close, and Git worktrees."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOMCTL = os.path.join(REPO_ROOT, "scripts", "roomctl.py")


class WarRoomE2ETests(unittest.TestCase):
    def _run_cli(self, *args: str, expect_ok: bool = True) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "WARROOM_SKIP_REGISTRY": "1"}
        proc = subprocess.run(
            [sys.executable, ROOMCTL, *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if expect_ok and proc.returncode != 0:
            self.fail(
                f"CLI failed ({proc.returncode}): {args}\nSTDERR: {proc.stderr}\nSTDOUT: {proc.stdout}"
            )
        if not expect_ok and proc.returncode == 0:
            self.fail(f"Expected CLI failure but succeeded: {args}")
        return proc

    def test_rbac_file_locks_code_masked_mentions_and_4eyes_close(self) -> None:
        tmp_root = tempfile.mkdtemp(prefix="warroom_e2e_nongit_")
        try:
            with open(os.path.join(tmp_root, "calc.py"), "w", encoding="utf-8") as f:
                f.write("def divide(a, b):\n    return a / b\n")
            with open(os.path.join(tmp_root, "utils.py"), "w", encoding="utf-8") as f:
                f.write("def greet(name):\n    return 'hi ' + name\n")

            res = json.loads(
                self._run_cli(
                    "init",
                    "--workspace",
                    tmp_root,
                    "--title",
                    "Tri-Agent Audit",
                    "--goal",
                    "Audit and fix division & greeting bugs",
                    "--leader",
                    "agy",
                    "--isolation",
                    "worktree",
                    "--seat",
                    "agy:host:leader:Interactive Leader",
                    "--seat",
                    "claude:mock:reviewer:Read-only Auditor",
                    "--seat",
                    "codex1:mock:worker:Primary Fixer",
                    "--seat",
                    "codex2:mock:worker:Secondary Fixer",
                ).stdout
            )
            self.assertEqual(res["isolation_mode"], "file-lock")
            room_dir = res["room_dir"]

            mock_scripts = {
                "claude": [
                    (
                        '<room_op>{"op":"issue_create","title":"ZeroDivisionError in divide()","severity":"P0","kind":"bug","files":["calc.py"],"description":"b==0 crashes"}</room_op>\n'
                        '<room_op>{"op":"issue_create","title":"Type validation in divide()","severity":"P2","kind":"logic","files":["calc.py"],"description":"non-numeric input"}</room_op>\n'
                        '<room_op>{"op":"issue_create","title":"Strip whitespace in greet()","severity":"P3","kind":"bug","files":["utils.py"],"description":"leading spaces"}</room_op>\n'
                        "Filed 3 tickets (`@codex2` inside backticks must stay masked); handing P0 to @codex1."
                    ),
                    (
                        '<room_op>{"op":"issue_close","id":"ISS-001","note":"Verified zero-guard and unit test pass"}</room_op>\n'
                        "ISS-001 verified and closed; reporting back to @agy."
                    ),
                ],
                "codex1": [
                    (
                        '<room_op>{"op":"issue_claim","id":"ISS-001"}</room_op>\n'
                        '<room_op>{"op":"issue_resolve","id":"ISS-001","evidence":"Added b == 0 guard; pytest 2/2 passed"}</room_op>\n'
                        "Resolved ISS-001; ready for @claude verification."
                    ),
                ],
            }
            with open(os.path.join(room_dir, "mock_scripts.json"), "w", encoding="utf-8") as f:
                json.dump(mock_scripts, f, ensure_ascii=False)

            post_out = json.loads(
                self._run_cli(
                    "--room", room_dir, "post", "--as", "agy", "-m", "Start review @claude"
                ).stdout
            )
            self.assertEqual(post_out["woken"], ["claude"])

            loop_out = json.loads(
                self._run_cli("--room", room_dir, "loop", "--max-hops", "8").stdout
            )
            self.assertEqual(loop_out["stop_reason"], "host_turn_ready")
            self.assertEqual(loop_out["hops_executed"], 3)

            # Read-only reviewer seats cannot claim issues for editing.
            err_rev = self._run_cli(
                "--room", room_dir, "issue", "claim", "ISS-002", "--as", "claude", expect_ok=False
            )
            self.assertIn("read-only", err_rev.stderr)

            # File-level mutex prevents concurrent edits to overlapping declared paths.
            self._run_cli("--room", room_dir, "issue", "claim", "ISS-002", "--as", "codex1")
            self._run_cli(
                "--room",
                room_dir,
                "issue",
                "create",
                "--as",
                "claude",
                "--title",
                "Docstring",
                "--files",
                "calc.py",
            )
            lock_err = self._run_cli(
                "--room", room_dir, "issue", "claim", "ISS-004", "--as", "codex2", expect_ok=False
            )
            self.assertIn("FILE_LOCK_CONFLICT", lock_err.stderr)

            # Non-overlapping file claims proceed in parallel.
            self._run_cli("--room", room_dir, "issue", "claim", "ISS-003", "--as", "codex2")
            self._run_cli(
                "--room",
                room_dir,
                "issue",
                "resolve",
                "ISS-003",
                "--as",
                "codex2",
                "--evidence",
                "Stripped whitespace",
            )

            # Four-eyes verification prevents the assignee from closing their own patch.
            self_close_err = self._run_cli(
                "--room", room_dir, "issue", "close", "ISS-003", "--as", "codex2", expect_ok=False
            )
            self.assertIn("4-eyes verification required", self_close_err.stderr)

            self._run_cli(
                "--room", room_dir, "issue", "close", "ISS-003", "--as", "claude", "--note", "LGTM"
            )
            self._run_cli(
                "--room",
                room_dir,
                "issue",
                "wontfix",
                "ISS-004",
                "--as",
                "agy",
                "--reason",
                "Out of scope",
            )

            self.assertTrue(os.path.isfile(os.path.join(room_dir, "BOARD.md")))
            self.assertTrue(os.path.isfile(os.path.join(room_dir, "BOARD.html")))
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_git_worktree_isolation_and_cleanup(self) -> None:
        tmp_git = tempfile.mkdtemp(prefix="warroom_e2e_git_")
        try:
            subprocess.run(["git", "-C", tmp_git, "init"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", tmp_git, "config", "user.email", "ci@example.com"], check=True
            )
            subprocess.run(["git", "-C", tmp_git, "config", "user.name", "CI"], check=True)
            with open(os.path.join(tmp_git, "app.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            subprocess.run(["git", "-C", tmp_git, "add", "app.py"], check=True)
            subprocess.run(
                ["git", "-C", tmp_git, "commit", "-m", "init"], check=True, capture_output=True
            )

            res = json.loads(
                self._run_cli(
                    "init",
                    "--workspace",
                    tmp_git,
                    "--leader",
                    "agy",
                    "--isolation",
                    "worktree",
                    "--seat",
                    "agy:host:leader:Leader",
                    "--seat",
                    "codex:mock:worker:Isolated Worker",
                ).stdout
            )
            self.assertEqual(res["isolation_mode"], "worktree")
            room_dir = res["room_dir"]
            wt_cwd = res["seats"]["codex"]["cwd"]
            self.assertNotEqual(wt_cwd, tmp_git)
            self.assertTrue(os.path.isdir(wt_cwd))

            with open(os.path.join(wt_cwd, "app.py"), "w", encoding="utf-8") as f:
                f.write("x = 42\n")
            with open(os.path.join(tmp_git, "app.py"), encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "x = 1")

            diff_out = self._run_cli(
                "--room", room_dir, "worktree", "diff", "--seat", "codex"
            ).stdout
            self.assertIn("+x = 42", diff_out)
            self._run_cli("--room", room_dir, "worktree", "cleanup")
            self.assertFalse(os.path.exists(wt_cwd))
        finally:
            shutil.rmtree(tmp_git, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
