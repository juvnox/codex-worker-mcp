import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("cw", ROOT / "server/codex_worker_mcp.py")
cw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cw)


def call(tool, **args):
    return json.loads(cw.dispatch("tools/call", {"name": tool, "arguments": args})["content"][0]["text"])


class WorkerTests(unittest.TestCase):
    def test_background_joins_and_retains_full_text(self):
        started, finish = threading.Event(), threading.Event()
        body = "甲乙" * 1500

        def run(**kw):
            started.set()
            self.assertTrue(finish.wait(3))
            return dict(status="completed", session_id="s1", summary=body, full_summary=body)

        args = dict(workspace=str(ROOT), task="read")
        with patch.object(cw, "run_task", side_effect=run) as mock:
            try:
                first = call(cw.TOOL_SINGLE, **args, background=True)
                self.assertTrue(started.wait(2))
                duplicate = call(cw.TOOL_SINGLE, **args, background=True)
                self.assertEqual(first, duplicate)
                self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=first["run_id"])["status"], "running")
            finally:
                finish.set()
            rid = first["run_id"]
            short = call(cw.TOOL_GET_RESULT, run_id=rid, wait_seconds=3)
            self.assertLessEqual(len(short["summary"]), 180)
            self.assertEqual(short["session_id"], "s1")
            self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rid, task_id="task")["full_summary"], body)
            mock.assert_called_once()
            self.assertNotEqual(call(cw.TOOL_SINGLE, **args)["run_id"], rid)

    def test_parallel_batch_has_one_shared_verify_and_full_diagnostics(self):
        barrier = threading.Barrier(4)
        def run(task_id, verify_cmd, batch_verify, **kwargs):
            barrier.wait(timeout=3)
            self.assertIsNone(verify_cmd)
            self.assertEqual(batch_verify, "build")
            return dict(id=task_id, status="completed", summary=task_id, full_summary=task_id * 200)
        items = [dict(task=str(i), id=str(i), verify_cmd="build") for i in range(4)]
        with patch.object(cw, "run_task", side_effect=run), patch.object(cw, "observe_git") as git, patch.object(
            cw, "run_verify_cmd", return_value=("verify_failed", 17, "expected failure")
        ) as verify:
            rec = call(cw.TOOL_BATCH, background=False, workspace=str(ROOT), tasks=items, verify_cmd="build")
            self.assertEqual(rec["status"], "failed")
            self.assertEqual(rec["verify_exit_code"], 17)
            self.assertEqual([r["id"] for r in rec["results"]], list("0123"))
            verify.assert_called_once()
            git.assert_not_called()
            self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rec["run_id"], task_id="@batch")["verify_output"], "expected failure")
            self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rec["run_id"], task_id="1")["full_summary"], "1" * 200)

    def test_preflight_invalid_batch_does_not_dispatch(self):
        with patch.object(cw, "run_task") as run:
            r = call(cw.TOOL_BATCH, background=False, workspace=str(ROOT), tasks=[{"task": "one"}, {"task": "two", "timeout_seconds": "x"}])
            self.assertEqual(r["status"], "failed")
            run.assert_not_called()

    def test_single_defaults_to_no_git(self):
        class FakeServer:
            def run_turn(self, **kw):
                if "special-criterion" not in kw["prompt"]:
                    raise AssertionError("missing prompt")
                return {
                    "thread_id": "t-1",
                    "turn_id": "turn-1",
                    "model": "test-model",
                    "reasoning_effort": "low",
                    "sandbox": kw["sandbox"],
                    "cli_service_tier": "default",
                    "status": "completed",
                    "error": None,
                    "reply": "fixture answer",
                    "dispatched": True,
                    "foreign_events": 0,
                    "startup_ms": 5,
                    "codex_ms": 10,
                }
            def stderr_tail(self):
                return ""
        with patch.object(cw, "resolve_execution_config", return_value=({"model": None, "effort": None, "service_tier": None}, None, "read-only", "")), patch.object(
            cw, "find_codex_cli", return_value="test-cli"
        ), patch.object(cw, "get_app_server", return_value=FakeServer()), patch.object(cw, "observe_git") as git:
            r = call(cw.TOOL_SINGLE, background=False, workspace=str(ROOT), task="special-criterion")
            self.assertEqual(r["summary"], "fixture answer")
            git.assert_not_called()
            git.return_value = {"workspace_git_changed_files": ["a"]}
            r = call(cw.TOOL_SINGLE, background=False, workspace=str(ROOT), task="special-criterion", include_git=True)
            git.assert_called_once()
            self.assertEqual(r["workspace_git_changed_files"], ["a"])

    def test_grandchild_inherits_stdout_without_delaying_launcher_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            signal = Path(tmp, "stop")
            marker = Path(tmp, "done")
            child = ("from pathlib import Path\nimport time\n"
                     f"for i in range(200):\n if Path({str(signal)!r}).exists(): break\n time.sleep(.03)\n"
                     f"Path({str(marker)!r}).touch()")
            launcher = ("import subprocess,sys; subprocess.Popen([sys.executable,'-c',"
                        + repr(child) + "], stdout=sys.stdout, stderr=sys.stderr); print('ready')")
            try:
                t0 = time.monotonic()
                code, raw, _ = cw.capture([sys.executable, "-c", launcher], tmp, 3)
                self.assertEqual((code, raw.strip()), (0, b"ready"))
                self.assertLess(time.monotonic() - t0, 3)
            finally:
                signal.touch()
                for _ in range(100):
                    if marker.exists():
                        break
                    time.sleep(.03)

    def test_verify_shell_preserves_native_failure(self):
        command = ('& "' + sys.executable + '" -c "print(123); import sys; sys.exit(7)"'
                   if os.name == "nt" else '"' + sys.executable + '" -c "print(123); import sys; sys.exit(7)"')
        status, code, output = cw.run_verify_cmd(str(ROOT), command, 10)
        self.assertEqual((status, code), ("verify_failed", 7))
        self.assertIn("123", output)

    def test_capture_timeout_is_bounded(self):
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            cw.capture([sys.executable, "-c", "import time;time.sleep(20)"], str(ROOT), .3)
        self.assertLess(time.monotonic() - t0, 8)

    def test_interrupted_host_recovers_original_worker(self):
        finish = threading.Event()
        def run(**args):
            self.assertTrue(finish.wait(4))
            return dict(status="completed", session_id="original-session", full_summary="done")
        with tempfile.TemporaryDirectory() as other, patch.object(cw, "run_task", side_effect=run) as mock:
            try:
                start = call(cw.TOOL_SINGLE, workspace=str(ROOT), task="OrderDetail", background=True)
                # New host turn has no run_id and changed instructions.
                lookup = call(cw.TOOL_GET_RESULT, workspace=str(ROOT / "tests" / ".."))
                row = next(r for r in lookup["runs"] if r["run_id"] == start["run_id"])
                self.assertEqual((row["status"], row["task"]), ("running", "OrderDetail"))
                self.assertEqual(call(cw.TOOL_GET_RESULT, workspace=other)["runs"], [])
            finally:
                finish.set()
            receipt = call(cw.TOOL_GET_RESULT, run_id=row["run_id"], wait_seconds=4)
            self.assertEqual(receipt["session_id"], "original-session")
            self.assertEqual(call(cw.TOOL_GET_RESULT, workspace=str(ROOT))["runs"][0]["status"], "completed")
            mock.assert_called_once()

    def test_default_ack_and_canonical_workspace_share_worker(self):
        release = threading.Event()
        def run(**kwargs):
            if not release.wait(3):
                raise TimeoutError("did not get early acknowledgement")
            return dict(status="completed", full_summary="one")
        with patch.object(cw, "run_task", side_effect=run) as worker:
            try:
                initial = call(cw.TOOL_SINGLE, workspace=str(ROOT), task="handoff")
                retry = call(cw.TOOL_SINGLE, workspace=str(ROOT / "tests" / ".."), task="handoff",
                             agent="worker", include_git=False)
                self.assertEqual(initial["status"], "running")
                self.assertEqual(initial["run_id"], retry["run_id"])
            finally:
                release.set()
            final = call(cw.TOOL_GET_RESULT, run_id=initial["run_id"], wait_seconds=4)
            self.assertEqual(final["summary"], "one")
            worker.assert_called_once()

    def test_targeted_wait_returns_before_slow_sibling_and_shared_verify(self):
        release = threading.Event()
        def run(task_id, **kw):
            if task_id == "slow" and not release.wait(4):
                raise TimeoutError("early item was blocked")
            return dict(id=task_id, status="completed", verification_status="unverified",
                        full_summary=task_id * 300, session_id=task_id + "-session")
        with patch.object(cw, "run_task", side_effect=run), patch.object(
            cw, "run_verify_cmd", return_value=("verified", 0, "ok")
        ) as verify:
            rid = call(cw.TOOL_BATCH, workspace=str(ROOT), tasks=[dict(id=k, task=k) for k in ("fast","slow")],
                       verify_cmd="build")["run_id"]
            try:
                short = call(cw.TOOL_GET_RESULT, run_id=rid, task_id="fast", wait_seconds=2, brief=True)
                self.assertEqual(short["session_id"], "fast-session")
                self.assertLessEqual(len(short["summary"]), 180)
                self.assertEqual(short["verification_status"], "unverified")
                self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rid)["status"], "running")
                self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rid, task_id="fast")["full_summary"], "fast" * 300)
                verify.assert_not_called()
            finally:
                release.set()
            self.assertEqual(call(cw.TOOL_GET_RESULT, run_id=rid, wait_seconds=4)["verification_status"], "verified")
            verify.assert_called_once()
