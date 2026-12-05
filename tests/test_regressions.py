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
