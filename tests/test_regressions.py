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

from test_codex_worker import ROOT, call, cw


class FakeAppServer(cw.AppServerClient):
    """In-memory deterministic AppServerClient for protocol regression tests."""

    def __init__(self):
        super().__init__(cli_path="fake", cwd=ROOT)
        self._seq = 0
        self.interrupts = []
        self.turn_starts = []

    def is_alive(self):
        return not self._closed

    def _send(self, obj):
        pass

    def request(self, method, params, timeout=60):
        if method == "thread/start":
            with self._lock:
                self._seq += 1
                tid = f"thread-{self._seq}"
            return {
                "thread": {"id": tid},
                "model": params.get("model") or "test-model",
                "reasoningEffort": (params.get("config") or {}).get("model_reasoning_effort") or "low",
                "sandbox": params.get("sandbox") or "workspace-write",
                "serviceTier": params.get("serviceTier") or "default",
            }
        if method == "turn/start":
            tid = params["threadId"]
            turn_id = f"turn-for-{tid}"
            with self._lock:
                self.turn_starts.append((tid, turn_id))
            return {"turn": {"id": turn_id}}
        if method == "turn/interrupt":
            with self._lock:
                self.interrupts.append((params["threadId"], params["turnId"]))
            self._dispatch_incoming({
                "method": "turn/completed",
                "params": {"threadId": params["threadId"], "turn": {"id": params["turnId"], "status": "interrupted"}},
            })
            return {}
        return {}

    def simulate_eof(self):
        with self._lock:
            self._closed = True
            for q in self._thread_queues.values():
                q.put({"method": "__eof__", "params": {}})


class Regressions(unittest.TestCase):
    def test_bad_input_then_ping(self):
        data = b'null\n\xff\n{"id":2,"method":"ping"}\n'
        p = subprocess.run([sys.executable, cw.__file__], input=data,
                           capture_output=True, timeout=5, check=True)
        a, b, ping = map(json.loads, p.stdout.splitlines())
        self.assertEqual([a["error"]["code"], b["error"]["code"]], [-32600, -32700])
        self.assertEqual(ping["result"], {})

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_timeout_stops_descendant(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = "(touch started; sleep 1; touch leaked) & wait"
            self.assertEqual(cw.run_verify_cmd(tmp, cmd, .5)[1], -1)
            self.assertTrue(Path(tmp, "started").exists())
            time.sleep(1.1)
            self.assertFalse(Path(tmp, "leaked").exists())

    def test_sandbox_fallback(self):
        with patch.object(cw, "load_settings", return_value={"defaults_from": "worker"}), \
             patch.object(cw, "load_agent_profile", return_value={}) as profile:
            def resolve(value=None):
                return cw.resolve_execution_config("worker", value, None, None, None)[2]
            self.assertEqual(resolve(), "workspace-write")
            self.assertEqual(resolve("danger-full-access"), "danger-full-access")
            profile.return_value = {"sandbox_mode": "typo"}
            with self.assertRaises(ValueError):
                resolve()

    def test_read_only_filesystem_diagnostic(self):
        self.assertEqual(cw.diagnostic("Read-only file system (os error 30)"), "文件系统只读")

    def test_interleaved_notifications_do_not_crosstalk(self):
        srv = FakeAppServer()
        results = {}
        started = {}
        barrier = threading.Barrier(3)

        def on_started(name):
            def _cb(tid, turn_id):
                started[name] = (tid, turn_id)
                barrier.wait(timeout=3)
            return _cb

        def run_one(name):
            results[name] = srv.run_turn(
                cwd=ROOT, prompt=name, sandbox="read-only",
                deadline=time.monotonic() + 5, on_turn_started=on_started(name),
            )

        t_a = threading.Thread(target=run_one, args=("A",))
        t_b = threading.Thread(target=run_one, args=("B",))
        t_a.start()
        t_b.start()
        barrier.wait(timeout=3)

        tid_a, turn_a = started["A"]
        tid_b, turn_b = started["B"]
        for ev in (
            {"method": "item/completed", "params": {"threadId": tid_b, "turnId": turn_b, "item": {"type": "agentMessage", "text": "B-OK"}}},
            {"method": "item/completed", "params": {"threadId": tid_a, "turnId": "stale-turn", "item": {"type": "agentMessage", "text": "WRONG-A"}}},
            {"method": "item/completed", "params": {"threadId": tid_a, "turnId": turn_a, "item": {"type": "agentMessage", "text": "A-OK"}}},
            {"method": "turn/completed", "params": {"threadId": tid_b, "turn": {"id": turn_b, "status": "completed"}}},
            {"method": "turn/completed", "params": {"threadId": tid_a, "turn": {"id": turn_a, "status": "completed"}}},
        ):
            srv._dispatch_incoming(ev)

        t_a.join(timeout=3)
        t_b.join(timeout=3)
        self.assertEqual((results["A"]["status"], results["A"]["reply"], results["A"]["foreign_events"]), ("completed", "A-OK", 1))
        self.assertEqual((results["B"]["status"], results["B"]["reply"], results["B"]["foreign_events"]), ("completed", "B-OK", 0))

    def test_timeout_interrupts_single_turn_without_affecting_sibling(self):
        srv = FakeAppServer()
        results = {}
        started = {}
        barrier = threading.Barrier(3)

        def run_one(name, budget):
            def _cb(tid, turn_id):
                started[name] = (tid, turn_id)
                barrier.wait(timeout=3)
            results[name] = srv.run_turn(
                cwd=ROOT, prompt=name, sandbox="read-only",
                deadline=time.monotonic() + budget, on_turn_started=_cb,
            )

        t_a = threading.Thread(target=run_one, args=("A", 1.15))
        t_b = threading.Thread(target=run_one, args=("B", 5.0))
        t_a.start()
        t_b.start()
        barrier.wait(timeout=3)

        # Let A time out first, then complete B cleanly on the same resident server.
        t_a.join(timeout=4)
        tid_b, turn_b = started["B"]
        srv._dispatch_incoming({"method": "item/completed", "params": {"threadId": tid_b, "turnId": turn_b, "item": {"type": "agentMessage", "text": "B-SURVIVED"}}})
        srv._dispatch_incoming({"method": "turn/completed", "params": {"threadId": tid_b, "turn": {"id": turn_b, "status": "completed"}}})
        t_b.join(timeout=3)

        self.assertEqual(results["A"]["status"], "timeout")
        self.assertEqual(srv.interrupts, [started["A"]])
        self.assertEqual((results["B"]["status"], results["B"]["reply"]), ("completed", "B-SURVIVED"))

    def test_disconnect_after_turn_start_does_not_retry(self):
        srv = FakeAppServer()
        orig_run_turn = srv.run_turn

        def run_then_drop(**kw):
            def _drop(tid, turn_id):
                threading.Timer(0.05, srv.simulate_eof).start()
            return orig_run_turn(**kw, on_turn_started=_drop)

        srv.run_turn = run_then_drop
        with patch.object(cw, "resolve_execution_config", return_value=({"model": None, "effort": None, "service_tier": None}, None, "workspace-write", "")), \
             patch.object(cw, "find_codex_cli", return_value="test-cli"), \
             patch.object(cw, "get_app_server", return_value=srv) as get_srv:
            r = call(cw.TOOL_SINGLE, background=False, workspace=str(ROOT), task="write something")
            self.assertEqual(r["status"], "failed")
            self.assertIn("不自动重跑", r["summary"])
            get_srv.assert_called_once()
            self.assertEqual(len(srv.turn_starts), 1)

    def test_summarize_action_strips_args_and_file_contents(self):
        cmd1 = cw.summarize_action({"type": "commandExecution", "command": "git status --secret=12345"})
        self.assertEqual(cmd1, "运行命令: git")
        self.assertNotIn("12345", cmd1)
        cmd2 = cw.summarize_action({"type": "commandExecution", "command": ["powershell", "-Command", "rg SECRET_TOKEN src/"]})
        self.assertEqual(cmd2, "运行命令: rg")
        self.assertNotIn("SECRET_TOKEN", cmd2)
        cmd3 = cw.summarize_action({"type": "commandExecution", "command": ["powershell", "-Command", "$tok = 'MY_SECRET_VAL'; pytest -q"]})
        self.assertEqual(cmd3, "运行命令: pytest")
        self.assertNotIn("MY_SECRET_VAL", cmd3)
        cmd4 = cw.summarize_action({"type": "commandExecution", "command": "API_KEY=sk-secret999 python -c 'print(1)'"})
        self.assertEqual(cmd4, "运行命令: python")
        self.assertNotIn("sk-secret999", cmd4)
        cmd5 = cw.summarize_action({"type": "commandExecution", "command": ["sh", "-c", "TOKEN=topsecret123; echo hi"]})
        self.assertEqual(cmd5, "运行命令: echo")
        self.assertNotIn("topsecret123", cmd5)
        cmd6 = cw.summarize_action({"type": "commandExecution", "command": 'API_KEY="my secret value" pytest -q'})
        self.assertEqual(cmd6, "运行命令: pytest")
        self.assertNotIn("secret", cmd6)
        self.assertNotIn("value", cmd6)
        cmd7 = cw.summarize_action({"type": "commandExecution", "command": ["sh", "-c", 'FOO="hello secret"; rg needle']})
        self.assertEqual(cmd7, "运行命令: rg")
        self.assertNotIn("secret", cmd7)
        cmd8 = cw.summarize_action({"type": "commandExecution", "command": 'FOO="unclosed secret pytest'})
        self.assertEqual(cmd8, "运行终端命令")
        self.assertNotIn("secret", cmd8)
        fc = cw.summarize_action({"type": "fileChange", "changes": [{"path": "src/components/App.vue", "diff": "SECRET_BODY"}, {"path": "src/main.ts"}]})
        self.assertEqual(fc, "修改文件: App.vue 等 2 处")
        self.assertNotIn("SECRET_BODY", fc)
        long_name = "a" * 120 + ".tsx"
        fc_long = cw.summarize_action({"type": "fileChange", "changes": [{"path": f"src/{long_name}"}]})
        self.assertLessEqual(len(fc_long), cw.MAX_ACTION_CHARS)
        self.assertIn("…", fc_long)

    def test_unconfirmed_model_is_not_backfilled_after_turn_ends(self):
        srv = FakeAppServer()
        orig_req = srv.request

        def req_no_model(method, params, timeout=60):
            res = orig_req(method, params, timeout=timeout)
            if method == "thread/start":
                res.pop("model", None)
                res.pop("reasoningEffort", None)
                res.pop("serviceTier", None)
            return res

        srv.request = req_no_model
        orig_run_turn = srv.run_turn

        def run_and_finish(**kw):
            def _finish(tid, turn_id):
                srv._dispatch_incoming({"method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "agentMessage", "text": "done"}}})
                srv._dispatch_incoming({"method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}}})
            return orig_run_turn(**kw, on_turn_started=_finish)

        srv.run_turn = run_and_finish
        with patch.object(cw, "resolve_execution_config", return_value=({"model": "gpt-6-luna", "effort": "low", "service_tier": "priority"}, "fast", "read-only", "")), \
             patch.object(cw, "find_codex_cli", return_value="test-cli"), \
             patch.object(cw, "get_app_server", return_value=srv):
            rec = call(cw.TOOL_SINGLE, background=False, workspace=str(ROOT), task="check")
            detail = call(cw.TOOL_GET_RESULT, run_id=rec["run_id"], task_id="task")
            self.assertEqual(detail["model"], "未确认")
            self.assertNotIn("model", cw.JOBS[rec["run_id"]]["progress"]["task"])

    def test_batch_progress_tracks_submitted_running_model_and_completion(self):
        started_two = threading.Barrier(3)
        allow_finish = {k: threading.Event() for k in ("t1", "t2", "t3", "t4")}
        call_lock = threading.Lock()
        seen = []

        def fake_run_task(task_id, on_progress=None, **kw):
            with call_lock:
                seen.append(task_id)
                idx = len(seen)
            if on_progress:
                on_progress({"status": "running", "model": "gpt-6-luna" if task_id in ("t1", "t3") else "gpt-6.2-sol"})
                on_progress({"last_action": "运行命令: rg"})
            if idx <= 2:
                started_two.wait(timeout=3)
            self.assertTrue(allow_finish[task_id].wait(timeout=5))
            if task_id == "t1":
                return dict(id=task_id, status="failed", model="未确认", error="boom")
            return dict(id=task_id, status="completed", model="gpt-6.2-sol", full_summary=f"ok-{task_id}")

        items = [
            {"id": "t1", "agent": "explorer", "task": "scan 1"},
            {"id": "t2", "agent": "worker", "task": "edit 2"},
            {"id": "t3", "agent": "explorer", "task": "scan 3"},
            {"id": "t4", "agent": "worker", "task": "edit 4"},
        ]
        with patch.object(cw, "run_task", side_effect=fake_run_task):
            try:
                first = call(cw.TOOL_BATCH, workspace=str(ROOT), tasks=items, max_concurrency=2, background=True)
                self.assertEqual((first["status"], first["submitted"], first["max_concurrency"]), ("running", 4, 2))
                self.assertEqual(len(first["items"]), 4)
                rid = first["run_id"]

                started_two.wait(timeout=3)
                mid = call(cw.TOOL_GET_RESULT, run_id=rid, wait_seconds=0)
                self.assertEqual((mid["submitted"], mid["running"], mid["queued"], mid["finished"], mid["succeeded"], mid["failed"], mid["blocked"]), (4, 2, 2, 0, 0, 0, 0))
                running_items = [x for x in mid["items"] if x["status"] == "running"]
                queued_items = [x for x in mid["items"] if x["status"] == "queued"]
                self.assertEqual(len(running_items), 2)
                self.assertTrue(all("model" in x and x.get("last_action") == "运行命令: rg" for x in running_items))
                self.assertTrue(all("model" not in x for x in queued_items))

                # Complete t1 as failed while others still run
                allow_finish["t1"].set()
                t1_brief = call(cw.TOOL_GET_RESULT, run_id=rid, task_id="t1", wait_seconds=3, brief=True)
                self.assertEqual(t1_brief["status"], "failed")
                after_one = call(cw.TOOL_GET_RESULT, run_id=rid, wait_seconds=0)
                self.assertEqual((after_one["finished"], after_one["succeeded"], after_one["failed"], after_one["blocked"]), (1, 0, 1, 0))
                t1_row = next(x for x in after_one["items"] if x["id"] == "t1")
                self.assertEqual(t1_row["status"], "failed")
            finally:
                for ev in allow_finish.values():
                    ev.set()
            final = call(cw.TOOL_GET_RESULT, run_id=rid, wait_seconds=5)
            self.assertEqual(final["status"], "partial")
            self.assertEqual(final["failed"], 1)
