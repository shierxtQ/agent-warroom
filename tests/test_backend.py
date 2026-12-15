# Copyright 2026 Xiaotian Qiu.
# SPDX-License-Identifier: Apache-2.0
"""Backend unit tests for seat locking, room_op parsing, harness timeouts, and HTTP lifecycle safety.

Run from the repository root:
    python3 -B tests/test_backend.py -v
"""

from __future__ import annotations

import argparse
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import harnesses
import roomctl as ctl
import warroom_server as web


def operation(title: str) -> str:
    payload = {"op": "issue_create", "title": title}
    return "<room_op>" + json.dumps(payload) + "</room_op>"


def hold_result() -> harnesses.HarnessResult:
    return harnesses.HarnessResult(True, "[[NO_REPLY]]", "mock-sid")


def hold_turn(**kwargs: object) -> harnesses.HarnessResult:
    del kwargs
    sys.stdout.write("entered\n")
    sys.stdout.flush()
    mode = sys.stdin.readline().strip()
    if mode == "crash":
        os._exit(23)
    if mode == "silent":
        return hold_result()
    return harnesses.HarnessResult(True, operation("once"), "test-session")


class Wake(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        registry = patch.object(web, "register_room_dir")
        registry.start()
        self.addCleanup(registry.stop)
        seats = {
            key: {"role": "reviewer", "harness": "mock", "status": "active"}
            for key in ("alpha", "beta")
        }
        seats["lead"] = {"role": "leader", "harness": "host"}
        room = {
            "room_id": "test",
            "workspace": self.path,
            "leader": "lead",
            "seats": seats,
            "title": "fixture",
            "last_seq": 0,
        }
        ctl.save_state(self.path, room, [], [])
        self.post("human", "@alpha first")

    def post(self, sender: str, message: str, turn: str = "") -> None:
        args = argparse.Namespace(
            room=self.path,
            actor=sender,
            message=message,
            message_file=None,
            to=[],
            notice=False,
        )
        with patch.dict(os.environ, WARROOM_TURN_ID=turn), redirect_stdout(io.StringIO()):
            ctl.cmd_post(args)

    def start_child(self) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [sys.executable, "-B", __file__, "--hold", self.path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(child.__exit__, None, None, None)
        assert child.stdout is not None
        self.assertEqual(child.stdout.readline().strip(), "entered")
        return child

    def test_process_collision_and_late_message(self) -> None:
        child = self.start_child()
        with patch.object(ctl, "invoke_seat_harness", return_value=hold_result()) as harness:
            self.assertEqual(ctl.wake_single_seat(self.path, "alpha")["status"], "skipped_busy")
            result = web.roomctl.run_room_loop(self.path, max_hops=1)
            self.assertEqual(result["hops_executed"], 0)
            self.assertEqual(result["stop_reason"], "seats_busy")
            harness.assert_not_called()
        self.post("human", "@alpha second")
        self.post("alpha", "working", "turn-fixture")
        child.communicate("finish\n", timeout=5)
        self.assertEqual(child.returncode, 0)
        room, issues, _ = ctl.load_state(self.path)
        self.assertEqual([issue["title"] for issue in issues], ["once"])
        self.assertEqual(room["pending_wakes"]["alpha"]["since_seq"], 2)
        self.assertEqual(room["seats"]["alpha"]["last_delivered_seq"], 1)
        self.assertFalse(room.get("relay_paused"))
        with patch.object(ctl, "invoke_seat_harness", return_value=hold_result()) as harness:
            self.assertEqual(ctl.wake_single_seat(self.path, "alpha")["status"], "ok")
            self.assertIn("@alpha second", harness.call_args.kwargs["prompt"])
            self.assertEqual(
                ctl.wake_single_seat(self.path, "alpha")["status"], "skipped_no_unread"
            )
            harness.assert_called_once()

    def test_abrupt_exit_and_resume(self) -> None:
        child = self.start_child()
        child.communicate("crash\n", timeout=5)
        self.assertEqual(child.returncode, 23)
        self.assertIn("alpha", ctl.load_state(self.path)[0]["pending_wakes"])
        self.assertEqual(ctl.run_room_loop(self.path)["hops_executed"], 1)
        self.assertNotIn("alpha", ctl.load_state(self.path)[0]["pending_wakes"])

    def test_thread_collision_and_parallel_peer(self) -> None:
        self.post("human", "@beta too")
        entered = threading.Event()
        release = threading.Event()

        def wait_for_peer(
            *, env_extra: dict[str, str], **kwargs: object
        ) -> harnesses.HarnessResult:
            del kwargs
            if env_extra["WARROOM_ACTOR"] == "alpha":
                entered.set()
                self.assertTrue(release.wait(4))
            return hold_result()

        with (
            patch.object(ctl, "invoke_seat_harness", side_effect=wait_for_peer) as harness,
            ThreadPoolExecutor(2) as pool,
        ):
            first = pool.submit(ctl.wake_single_seat, self.path, "alpha")
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(ctl.wake_single_seat(self.path, "alpha")["status"], "skipped_busy")
                loop = ctl.run_room_loop(self.path, max_hops=3)
                self.assertEqual(loop["hops_executed"], 1)
                self.assertEqual(loop["stop_reason"], "seats_busy")
            finally:
                release.set()
            self.assertEqual(first.result()["status"], "ok")
            self.assertEqual(harness.call_count, 2)

    def test_serial_gate_and_silent_peer(self) -> None:
        child = self.start_child()
        self.post("human", "@beta second")
        with patch.object(ctl, "invoke_seat_harness", return_value=hold_result()) as harness:
            loop = ctl.run_room_loop(self.path, parallel=False)
            self.assertEqual(loop["stop_reason"], "seats_busy")
            harness.assert_not_called()
        reply = harnesses.HarnessResult(True, "findings", "mock-peer")
        with patch.object(ctl, "invoke_seat_harness", return_value=reply):
            self.assertEqual(ctl.wake_single_seat(self.path, "beta")["woken"], ["lead"])
        child.communicate("silent\n", timeout=5)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(ctl.run_room_loop(self.path)["stop_reason"], "host_turn_ready")

    def test_exception_retry_and_error_no_spin(self) -> None:
        with (
            patch.object(ctl, "invoke_seat_harness", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            ctl.wake_single_seat(self.path, "alpha")
        failure = harnesses.HarnessResult(False, "", "preserved", error="timeout", returncode=124)
        with patch.object(ctl, "invoke_seat_harness", return_value=failure):
            self.assertEqual(ctl.run_room_loop(self.path)["hops_executed"], 1)
        room = ctl.load_state(self.path)[0]
        self.assertEqual(room["seats"]["alpha"]["session_id"], "preserved")
        self.assertFalse(room["pending_wakes"])

    def test_apply_good_operations_once(self) -> None:
        reply = (
            operation("bad").removesuffix("</room_op>")
            + operation("first")
            + operation("last")
            + " normal"
        )
        with patch.object(
            ctl, "invoke_seat_harness", return_value=harnesses.HarnessResult(True, reply, "s")
        ):
            result = ctl.wake_single_seat(self.path, "alpha")
        _, issues, messages = ctl.load_state(self.path)
        self.assertEqual([item["title"] for item in issues], ["first", "last"])
        self.assertEqual(len(result["op_errors"]), 1)
        self.assertEqual(messages[-1]["text"], "normal")

    def test_stop_verifies_live_seat_lock_before_signaling_pid(self) -> None:
        child = self.start_child()
        try:
            self.assertTrue(ctl.is_seat_lock_held(self.path, "alpha"))
            self.assertFalse(ctl.is_seat_lock_held(self.path, "beta"))
            live_payload = {
                "seats": {
                    "alpha": {"state": "running", "pid": child.pid},
                    "beta": {"state": "running", "pid": 424242},
                }
            }
            with open(os.path.join(self.path, "live_status.json"), "w", encoding="utf-8") as fp:
                json.dump(live_payload, fp)

            with (
                patch.object(web.os, "killpg") as mock_killpg,
                patch.object(web.os, "kill") as mock_kill,
            ):
                terminated = web._terminate_active_seat_processes(self.path)

            self.assertEqual(terminated, [child.pid])
            if os.name == "posix":
                mock_killpg.assert_called_once_with(child.pid, signal.SIGTERM)
                mock_kill.assert_not_called()
        finally:
            child.communicate("silent\n", timeout=5)


class ServerHTTP(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        seats = {
            "lead": {"role": "leader", "harness": "host", "status": "active"},
            "claude": {"role": "reviewer", "harness": "mock", "status": "active"},
            "codex": {"role": "worker", "harness": "mock", "status": "active"},
        }
        room = {
            "room_id": "http-test",
            "workspace": self.path,
            "leader": "lead",
            "seats": seats,
            "title": "http-fixture",
            "last_seq": 0,
            "pending_wakes": {},
        }
        issue = {
            "id": "ISS-001",
            "title": "Edge case on empty input",
            "severity": "P1",
            "kind": "bug",
            "status": "IN_REVIEW",
            "reporter": "claude",
            "assignee": "codex",
            "files": ["app.py"],
            "evidence": "pytest passed",
            "comments": [],
        }
        ctl.save_state(self.path, room, [issue], [])

        registry = patch.object(web, "REGISTRY_FILE", os.path.join(self.path, "test_registry.json"))
        registry.start()
        self.addCleanup(registry.stop)
        reg_write = patch.object(web, "register_room_dir")
        reg_write.start()
        self.addCleanup(reg_write.stop)

        self.httpd = web.ThreadedHTTPServer(("127.0.0.1", 0), web.make_handler([self.path]))
        self.port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._shutdown_server)

    def _shutdown_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=2)

    def _post_json(self, route: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{route}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_reopen_via_api_enqueues_previous_assignee_wake(self) -> None:
        status, payload = self._post_json(
            "/api/issue",
            {
                "room": self.path,
                "action": "reopen",
                "id": "ISS-001",
                "as": "human",
                "reason": "Empty list still raises ValueError",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        room, issues, _ = ctl.load_state(self.path)
        self.assertEqual(issues[0]["status"], "REOPENED")
        self.assertIn("codex", room["pending_wakes"])

    def test_oversized_payload_returns_413(self) -> None:
        with patch.object(web, "MAX_JSON_BODY_BYTES", 64):
            status, payload = self._post_json(
                "/api/post",
                {
                    "room": self.path,
                    "as": "human",
                    "message": "x" * 256,
                    "auto_loop": False,
                },
            )
        self.assertEqual(status, 413)
        self.assertFalse(payload["ok"])


class Parsing(unittest.TestCase):
    def test_broken_first(self) -> None:
        first = operation("bad")
        for broken in [
            first.removesuffix("</room_op>"),
            first.replace("}", ""),
            "<room_op>{bad}</room_op>",
        ]:
            with self.subTest(broken=broken):
                ops, chat, errors = ctl.extract_room_ops(
                    "before " + broken + "\nmiddle " + operation("a") + operation("b") + " after"
                )
                self.assertEqual([op["title"] for op in ops], ["a", "b"])
                self.assertEqual(chat, "before \nmiddle  after")
                self.assertEqual(len(errors), 1)
                self.assertIn("offset", errors[0])

    def test_literals_and_embedded_tags(self) -> None:
        title = "literal <room_op> and </room_op>"
        ops, chat, errors = ctl.extract_room_ops("talk about <room_op> " + operation(title))
        self.assertFalse(errors)
        self.assertEqual(chat, "talk about <room_op>")
        self.assertEqual(ops[0]["title"], title)


class Timeout(unittest.TestCase):
    def test_stream_init_then_timeout(self) -> None:
        proc = Mock(
            stdin=io.StringIO(),
            stderr=io.StringIO(),
            pid=1,
            returncode=-9,
            stdout=io.StringIO('{"type":"system","subtype":"init","session_id":"retained"}\n'),
        )
        with (
            patch.object(harnesses, "_find_bin", return_value="mock"),
            patch.object(harnesses.subprocess, "Popen", return_value=proc),
            patch.object(harnesses, "update_live_seat"),
            patch.object(harnesses.time, "monotonic", side_effect=[0, 1, 20, 20]),
        ):
            result = harnesses.run_claude_turn("", ".", ".", "worker", timeout_sec=10)
        self.assertEqual((result.returncode, result.session_id), (124, "retained"))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--hold"]:
        with (
            patch.object(ctl, "invoke_seat_harness", hold_turn),
            patch.object(web, "register_room_dir"),
        ):
            ctl.wake_single_seat(sys.argv[2], "alpha")
    else:
        unittest.main()
