import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test_codex_worker import cw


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
