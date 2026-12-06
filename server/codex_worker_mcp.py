"""Local Codex CLI dispatcher for Antigravity (stdio MCP over resident codex app-server)."""
import atexit
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid

VERSION = "2.1.0"
SERVER_NAME = "codex-worker-mcp"

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_FILE = PLUGIN_ROOT / "settings.json"
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
SPEED_TIERS = {"standard": "default", "fast": "priority", "ultrafast": "ultrafast"}
SANDBOXES = ("danger-full-access", "workspace-write", "read-only")
SANDBOX_TYPE_MAP = {
    "readOnly": "read-only",
    "workspaceWrite": "workspace-write",
    "dangerFullAccess": "danger-full-access",
}

TOOL_SINGLE = "codex_run_task"
TOOL_BATCH = "codex_run_batch"
TOOL_GET_RESULT = "codex_get_result"

MAX_BATCH_TASKS = 100
MAX_REQUEST_SECONDS = 560  # Strictly below MCP timeoutSeconds=600
MAX_BATCH_LINE_CHARS = 180
MAX_ACTION_CHARS = 80
MAX_STORED_RUNS = 32

STDOUT_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
APP_SERVER_LOCK = threading.Lock()
APP_SERVER = None
ACTIVE_SESSIONS = set()
# Only completed runs count toward retention. Active identical submissions share a job.
JOBS = {}
IN_FLIGHT = {}
FINISHED = []


TASK_COMMON_PROPS = {
    "task": {
        "type": "string",
        "minLength": 1,
        "maxLength": 12000,
        "description": "Clear goal, constraints, and acceptance criteria.",
    },
    "agent": {
        "type": "string",
        "minLength": 1,
        "maxLength": 64,
        "description": "Local role profile; default worker.",
    },
    "sandbox": {
        "type": "string",
        "enum": list(SANDBOXES),
        "description": "Optional profile override.",
    },
    "files_hint": {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "maxItems": 20,
        "description": "Relevant paths.",
    },
    "verify_cmd": {
        "type": "string",
        "maxLength": 500,
        "description": "Server runs this after success.",
    },
    "session_id": {
        "type": "string",
        "minLength": 1,
        "maxLength": 128,
        "description": "Resume the same task.",
    },
    "model": {
        "type": "string",
        "description": "Optional model override.",
    },
    "reasoning_effort": {
        "type": "string",
        "enum": list(EFFORTS),
        "description": "Optional user-selected reasoning effort.",
    },
    "speed": {
        "type": "string",
        "enum": list(SPEED_TIERS),
        "description": "Optional speed override.",
    },
    "timeout_seconds": {
        "type": "integer",
        "minimum": 30,
        "maximum": MAX_REQUEST_SECONDS,
        "description": f"Total time budget in seconds for Codex + verification (default 300, max {MAX_REQUEST_SECONDS}).",
    },
}

RUN_OPTIONS = {
    "background": {"type": "boolean", "default": True, "description": "Default true: return run_id; false waits for completion."},
    "include_git": {"type": "boolean", "description": "Collect workspace-wide Git status after completion."},
}

TOOL_SINGLE_DEF = {
    "name": TOOL_SINGLE,
    "description": "Delegate one task. Returns a short receipt; task_id=task retrieves full detail.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace": {
                "type": "string",
                "minLength": 1,
                "description": "Absolute path to the target project root directory.",
            },
            **RUN_OPTIONS,
            **TASK_COMMON_PROPS,
        },
        "required": ["workspace", "task"],
        "additionalProperties": False,
    },
}

TOOL_BATCH_DEF = {
    "name": TOOL_BATCH,
    "description": "Run independent tasks concurrently. Root verify_cmd runs once after all succeed.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "workspace": {
                "type": "string",
                "minLength": 1,
                "description": "Absolute path to the target project root directory.",
            },
            "tasks": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_BATCH_TASKS,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 64,
                            "description": "Unique short label for this subtask (e.g. 'frontend', 'backend').",
                        },
                        **TASK_COMMON_PROPS,
                    },
                    "required": ["task"],
                    "additionalProperties": False,
                },
                "description": "List of independent subtasks to execute concurrently.",
            },
            **RUN_OPTIONS,
            "verify_cmd": TASK_COMMON_PROPS["verify_cmd"],
            "max_concurrency": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_BATCH_TASKS,
                "description": "Default: all tasks concurrently.",
            },
            "timeout_seconds": {
                "type": "integer",
                "minimum": 30,
                "maximum": MAX_REQUEST_SECONDS,
                "description": f"Shared deadline budget in seconds for the entire batch (default 480, max {MAX_REQUEST_SECONDS}).",
            },
        },
        "required": ["workspace", "tasks"],
        "additionalProperties": False,
    },
}

TOOL_GET_RESULT_DEF = {
    "name": TOOL_GET_RESULT,
    "description": "Get a receipt, or full details with task_id (single: task, batch: item id, batch verification: @batch). wait_seconds waits without polling.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "minLength": 1},
            "workspace": {"type": "string", "description": "Alone: recover active runs and last 3 completed runs in this project."},
            "wait_seconds": {"type": "integer", "minimum": 0, "maximum": MAX_REQUEST_SECONDS},
            "brief": {"type": "boolean", "description": "With task_id: short item receipt, even before batch ends."},
            "task_id": {"type": "string", "minLength": 1, "description": "Subtask id to inspect."},
        },
        "additionalProperties": False,
    },
}


def load_settings():
    settings = {"defaults_from": "worker", "model": None, "reasoning_effort": None, "speed": None}
    if SETTINGS_FILE.is_file():
        loaded = json.loads(SETTINGS_FILE.read_text("utf-8-sig"))
        if isinstance(loaded, dict):
            for k in settings:
                if k in loaded:
                    settings[k] = loaded[k]
    return settings


def validate_workspace(raw_path):
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("workspace 必须是非空的绝对目录路径")
    path = Path(raw_path.strip())
    if not path.is_absolute():
        raise ValueError("workspace 必须是绝对路径")
    if not path.exists() or not path.is_dir():
        raise ValueError(f"workspace 目录不存在：{raw_path}")
    resolved = path.resolve()
    if resolved.parent == resolved:
        raise ValueError("不允许将磁盘根目录作为 workspace")
    return resolved


def find_codex_cli():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    cfg = home / "config.toml"
    if cfg.is_file():
        try:
            m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", cfg.read_text("utf-8-sig", errors="replace"), re.I)
            if m and Path(m[1]).is_file():
                return m[1]
        except OSError:
            pass
    return shutil.which("codex.exe") or shutil.which("codex.cmd") or shutil.which("codex")


def kill_process_tree(proc):
    if os.name == "nt" and proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=5)
    except Exception:
        pass


def load_agent_profile(agent_name):
    if not isinstance(agent_name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", agent_name):
        raise ValueError("agent 名称格式无效")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    agent_file = home / "agents" / f"{agent_name}.toml"
    if not agent_file.is_file():
        if agent_name == "worker":
            return {}
        raise ValueError(f"找不到 Codex 角色配置：{agent_file}")
    return tomllib.loads(agent_file.read_text("utf-8-sig"))


def diagnostic(log):
    patterns = [
        ("文件系统只读", r"read-only file system|EROFS"),
        ("账户或额度", r"unauthorized|quota|usage limit|429 too many|please log in"),
        ("Windows 权限", r"access is denied|permission denied|os error 5|EPERM|EACCES|拒绝访问"),
        ("网络连接", r"connect|transport|dns|network|proxy|TLS"),
        ("启动路径", r"cannot find|not recognized|not found|不是内部|找不到"),
        ("配置或沙箱", r"sandbox|config|provisioning"),
        ("会话不存在", r"no session|session.*not found|could not find session|thread.*not found"),
    ]
    return next((label for label, pattern in patterns if re.search(pattern, log or "", re.I)), "未知")


def normalize_sandbox(value, fallback="未确认"):
    if isinstance(value, str) and value in SANDBOXES:
        return value
    if isinstance(value, dict):
        return SANDBOX_TYPE_MAP.get(value.get("type"), fallback)
    return fallback


_SHELL_SKIP_WORDS = frozenset({"if", "for", "while", "try", "set", "export", "env", "unset", "local", "declare", "readonly", "typeset"})


def _safe_cmd_verb(token):
    cand = token.strip("\"'")
    if not cand or cand.startswith(("$", "-")) or "=" in cand:
        return ""
    stem = Path(cand).stem
    if not stem or stem.lower() in _SHELL_SKIP_WORDS or not re.fullmatch(r"[A-Za-z0-9_.-]{1,24}", stem):
        return ""
    return stem


def _split_shell_tokens(text):
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return None


def _extract_command_verb(raw_cmd):
    if isinstance(raw_cmd, list):
        tokens = [str(x).strip() for x in raw_cmd if str(x).strip()]
    elif isinstance(raw_cmd, str):
        tokens = _split_shell_tokens(raw_cmd.strip())
        if not tokens:
            return ""
    else:
        return ""
    # Skip leading KEY=VAL env assignments (including quoted values with spaces)
    while tokens and "=" in tokens[0]:
        tokens.pop(0)
    if not tokens:
        return ""
    head = Path(tokens[0]).stem.lower()
    if head in ("powershell", "pwsh", "cmd", "sh", "bash", "zsh"):
        for idx, tok in enumerate(tokens[1:], start=1):
            if tok.lower() in ("-command", "-c", "/c") and idx + 1 < len(tokens):
                script = " ".join(tokens[idx + 1 :])
                # Cannot reliably split clauses when separators may appear inside quotes without full shell AST;
                # parse with shlex first, then walk clause boundaries cleanly.
                parts = _split_shell_tokens(script)
                if not parts:
                    return ""
                clauses = []
                cur = []
                for p in parts:
                    if p in (";", "&&", "||", "|"):
                        if cur:
                            clauses.append(cur)
                            cur = []
                    elif p.endswith(";") and len(p) > 1:
                        cur.append(p[:-1])
                        clauses.append(cur)
                        cur = []
                    else:
                        cur.append(p)
                if cur:
                    clauses.append(cur)
                for clause in clauses:
                    if clause[0] == "&":
                        clause = clause[1:]
                    if not clause:
                        continue
                    if clause[0].startswith("$") or (len(clause) > 1 and clause[1] == "="):
                        continue
                    while clause and "=" in clause[0]:
                        clause.pop(0)
                    if not clause:
                        continue
                    verb = _safe_cmd_verb(clause[0])
                    if verb:
                        return verb
                return ""
        return ""
    return _safe_cmd_verb(tokens[0])


def _cap_action(text):
    clean = re.sub(r"\s+", " ", text or "").strip()
    return clean if len(clean) <= MAX_ACTION_CHARS else clean[: MAX_ACTION_CHARS - 1] + "…"


def summarize_action(item):
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    if kind == "commandExecution":
        verb = _extract_command_verb(item.get("command") or item.get("cmd"))
        return _cap_action(f"运行命令: {verb}" if verb else "运行终端命令")
    if kind == "fileChange":
        changes = item.get("changes") or []
        names = [Path(c["path"]).name for c in changes if isinstance(c, dict) and c.get("path")]
        if not names:
            return "修改文件"
        first = names[0] if len(names[0]) <= 40 else names[0][:39] + "…"
        return _cap_action(f"修改文件: {first}" if len(names) == 1 else f"修改文件: {first} 等 {len(names)} 处")
    if kind in ("mcpToolCall", "toolCall"):
        name = str(item.get("tool") or item.get("name") or "工具")[:24]
        return _cap_action(f"调用工具: {name}")
    if kind == "webSearch":
        return "检索网页"
    if kind == "reasoning":
        return "思考中"
    if kind == "agentMessage":
        return "整理回复"
    return None


def resolve_execution_config(agent_name, sandbox, model, effort, speed):
    settings = load_settings()
    profile = load_agent_profile(agent_name) if settings.get("defaults_from") == "worker" or agent_name != "worker" else {}

    eff_model = model if model is not None else settings.get("model")
    eff_effort = effort if effort is not None else settings.get("reasoning_effort")
    eff_speed = speed if speed is not None else settings.get("speed")

    if eff_model is None:
        eff_model = profile.get("model")
    if eff_effort is None:
        eff_effort = profile.get("model_reasoning_effort")
    if eff_speed is None:
        tier = profile.get("service_tier")
        eff_speed = {"default": "standard", "priority": "fast"}.get(tier, tier)

    prof_sb = profile.get("sandbox_mode", "workspace-write")
    eff_sandbox = sandbox if sandbox is not None else prof_sb
    if eff_sandbox not in SANDBOXES:
        raise ValueError("sandbox 可选 " + ", ".join(SANDBOXES))

    if eff_model is not None:
        if not isinstance(eff_model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", eff_model):
            raise ValueError("请使用实际模型 ID，例如 gpt-5-codex")
    if eff_effort is not None and eff_effort not in EFFORTS:
        raise ValueError("思考深度可选 " + ", ".join(EFFORTS))
    if eff_speed is not None and (not isinstance(eff_speed, str) or eff_speed not in SPEED_TIERS):
        raise ValueError("速度可选 " + ", ".join(SPEED_TIERS))

    exec_opts = {
        "model": eff_model,
        "effort": eff_effort,
        "service_tier": SPEED_TIERS[eff_speed] if eff_speed is not None else None,
    }
    dev_instructions = str(profile.get("developer_instructions") or "").strip()
    return exec_opts, eff_speed, eff_sandbox, dev_instructions


class AppServerClient:
    """Thread-safe resident codex app-server client with strict (threadId, turnId) routing."""

    def __init__(self, cli_path, cwd=None):
        self.cli = cli_path
        self.cwd = str(cwd or PLUGIN_ROOT)
        self.proc = None
        self._next_id = 1
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending = {}
        self._thread_queues = {}
        self._early_events = {}
        self._stderr_chunks = []
        self._stderr_len = 0
        self._closed = False

    def is_alive(self):
        return (
            not self._closed
            and self.proc is not None
            and self.proc.poll() is None
        )

    def stderr_tail(self):
        with self._lock:
            return "".join(self._stderr_chunks)[-8000:]

    def start(self, timeout=30):
        self.proc = subprocess.Popen(
            [self.cli, "app-server"],
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        try:
            res = self.request(
                "initialize",
                {
                    "clientInfo": {"title": "Codex Worker MCP", "name": SERVER_NAME, "version": VERSION},
                    "capabilities": {
                        "experimentalApi": False,
                        "optOutNotificationMethods": [
                            "item/agentMessage/delta",
                            "item/reasoning/summaryTextDelta",
                            "item/reasoning/summaryPartAdded",
                            "item/reasoning/textDelta",
                        ],
                    },
                },
                timeout=timeout,
            )
            self.notify("initialized", {})
            return res
        except Exception:
            self.close()
            raise

    def _read_stderr(self):
        if not self.proc or not self.proc.stderr:
            return
        for raw in self.proc.stderr:
            text = raw.decode("utf-8", "replace")
            with self._lock:
                self._stderr_chunks.append(text)
                self._stderr_len += len(text)
                while self._stderr_len > 16000 and len(self._stderr_chunks) > 1:
                    self._stderr_len -= len(self._stderr_chunks.pop(0))

    def _read_stdout(self):
        if not self.proc or not self.proc.stdout:
            return
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict):
                self._dispatch_incoming(msg)
        with self._lock:
            self._closed = True
            for q in self._pending.values():
                q.put({"error": {"code": -32000, "message": "codex app-server 连接已断开"}})
            self._pending.clear()
            for q in self._thread_queues.values():
                q.put({"method": "__eof__", "params": {}})

    def _dispatch_incoming(self, msg):
        if "id" in msg and "method" in msg:
            try:
                self._send({"id": msg["id"], "error": {"code": -32601, "message": f"Unsupported: {msg['method']}"}})
            except Exception:
                pass
            return
        if "id" in msg:
            with self._lock:
                q = self._pending.pop(msg["id"], None)
            if q is not None:
                q.put(msg)
            return
        params = msg.get("params")
        if not isinstance(params, dict):
            return
        tid = params.get("threadId") or (params.get("thread") or {}).get("id")
        if not tid:
            return
        with self._lock:
            q = self._thread_queues.get(tid)
            if q is not None:
                q.put(msg)
            else:
                buf = self._early_events.setdefault(tid, [])
                if len(buf) < 256:
                    buf.append(msg)

    def _register_thread(self, tid):
        with self._lock:
            q = self._thread_queues.get(tid)
            if q is None:
                q = queue.Queue()
                self._thread_queues[tid] = q
            for ev in self._early_events.pop(tid, []):
                q.put(ev)
            return q

    def _unregister_thread(self, tid):
        if not tid:
            return
        with self._lock:
            self._thread_queues.pop(tid, None)
            self._early_events.pop(tid, None)

    def _send(self, obj):
        payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
        with self._write_lock:
            if not self.proc or not self.proc.stdin or self._closed:
                raise RuntimeError("codex app-server 连接已断开")
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except OSError as exc:
                raise RuntimeError(f"codex app-server 写入失败：{exc}") from exc

    def request(self, method, params, timeout=60):
        q = queue.Queue()
        with self._lock:
            if self._closed:
                raise RuntimeError("codex app-server 连接已断开")
            rid = self._next_id
            self._next_id += 1
            self._pending[rid] = q
        try:
            self._send({"id": rid, "method": method, "params": params})
        except Exception:
            with self._lock:
                self._pending.pop(rid, None)
            raise
        try:
            msg = q.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(rid, None)
            raise TimeoutError(f"codex app-server {method} 超时")
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"codex app-server {method} 失败：{detail}")
        return msg.get("result", {})

    def notify(self, method, params=None):
        self._send({"method": method, "params": params or {}})

    def interrupt(self, thread_id, turn_id, timeout=10):
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=timeout)

    def run_turn(
        self,
        *,
        cwd,
        prompt,
        model=None,
        effort=None,
        service_tier=None,
        sandbox="workspace-write",
        developer_instructions=None,
        thread_id=None,
        deadline=None,
        on_turn_started=None,
        on_progress=None,
    ):
        started = time.monotonic()
        eff_deadline = deadline if deadline is not None else (started + 300)
        rem = eff_deadline - time.monotonic()
        if rem <= 1:
            raise ValueError("超出共享请求截止时间，未启动 Codex")

        config_override = {}
        if effort:
            config_override["model_reasoning_effort"] = effort
        if service_tier:
            config_override["service_tier"] = service_tier

        tid = thread_id
        q = None
        dispatched = False
        try:
            if thread_id:
                q = self._register_thread(thread_id)
                th = self.request(
                    "thread/resume",
                    {
                        "threadId": thread_id,
                        "cwd": str(cwd),
                        "model": model,
                        "approvalPolicy": "never",
                        "sandbox": sandbox,
                        "serviceTier": service_tier,
                        "developerInstructions": developer_instructions or None,
                        "config": config_override or None,
                    },
                    timeout=min(60, max(1, eff_deadline - time.monotonic())),
                )
            else:
                th = self.request(
                    "thread/start",
                    {
                        "cwd": str(cwd),
                        "model": model,
                        "approvalPolicy": "never",
                        "sandbox": sandbox,
                        "serviceTier": service_tier,
                        "developerInstructions": developer_instructions or None,
                        "ephemeral": False,
                        "config": config_override or None,
                    },
                    timeout=min(60, max(1, eff_deadline - time.monotonic())),
                )
                tid = (th.get("thread") or {}).get("id") or th.get("threadId")
                q = self._register_thread(tid)

            tid = (th.get("thread") or {}).get("id") or th.get("threadId") or tid
            rem = eff_deadline - time.monotonic()
            if rem <= 1:
                raise ValueError("超出共享请求截止时间，未启动 Codex")

            turn_params = {
                "threadId": tid,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
            }
            if model:
                turn_params["model"] = model
            if effort:
                turn_params["effort"] = effort
            if service_tier:
                turn_params["serviceTier"] = service_tier

            turn_started_at = time.monotonic()
            dispatched = True
            turn_res = self.request("turn/start", turn_params, timeout=min(60, max(1, rem)))
            turn_id = (turn_res.get("turn") or {}).get("id") or turn_res.get("turnId")
            if on_progress:
                started_patch = {"status": "running"}
                if th.get("model"):
                    started_patch["model"] = th["model"]
                on_progress(started_patch)
            if on_turn_started:
                on_turn_started(tid, turn_id)

            last_msg = ""
            turn_status = None
            turn_error = None
            timed_out = False
            foreign_events = 0

            while True:
                rem = eff_deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    try:
                        self.interrupt(tid, turn_id, timeout=5)
                    except Exception:
                        pass
                    grace = time.monotonic() + 5
                    while time.monotonic() < grace:
                        try:
                            ev = q.get(timeout=max(0.05, grace - time.monotonic()))
                        except queue.Empty:
                            break
                        if ev.get("method") == "turn/completed":
                            ev_turn = (ev.get("params") or {}).get("turn") or {}
                            if not turn_id or ev_turn.get("id") == turn_id:
                                turn_status = ev_turn.get("status")
                                break
                    break
                try:
                    ev = q.get(timeout=min(0.5, rem))
                except queue.Empty:
                    continue
                method = ev.get("method", "")
                if method == "__eof__":
                    turn_status = "disconnected"
                    turn_error = "codex app-server 连接中断（任务已发出，不自动重跑）"
                    break
                ev_params = ev.get("params") or {}
                ev_tid = ev_params.get("threadId")
                if ev_tid and ev_tid != tid:
                    foreign_events += 1
                    continue
                if method in ("item/started", "item/completed"):
                    ev_turn_id = ev_params.get("turnId")
                    if ev_turn_id and turn_id and ev_turn_id != turn_id:
                        foreign_events += 1
                        continue
                    item = ev_params.get("item") or {}
                    if on_progress:
                        action = summarize_action(item)
                        if action:
                            on_progress({"last_action": action})
                    if method == "item/completed" and item.get("type") == "agentMessage":
                        text = item.get("text")
                        if not text and isinstance(item.get("content"), list):
                            text = "".join(c.get("text", "") for c in item["content"] if isinstance(c, dict))
                        if text:
                            last_msg = text
                elif method == "turn/completed":
                    ev_turn = ev_params.get("turn") or {}
                    if not turn_id or ev_turn.get("id") == turn_id:
                        turn_status = ev_turn.get("status")
                        turn_error = ev_turn.get("error")
                        break

            return {
                "thread_id": tid,
                "turn_id": turn_id,
                "model": th.get("model") or "未确认",
                "reasoning_effort": th.get("reasoningEffort") or "未确认",
                "sandbox": normalize_sandbox(th.get("sandbox"), sandbox),
                "cli_service_tier": th.get("serviceTier") or "未确认",
                "status": "timeout" if timed_out else (turn_status or "unknown"),
                "error": turn_error,
                "reply": last_msg.strip(),
                "dispatched": dispatched,
                "foreign_events": foreign_events,
                "startup_ms": round((turn_started_at - started) * 1000),
                "codex_ms": round((time.monotonic() - turn_started_at) * 1000),
            }
        finally:
            self._unregister_thread(tid)

    def close(self):
        with self._lock:
            self._closed = True
        if self.proc:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=3)
            except Exception:
                kill_process_tree(self.proc)


def get_app_server(cli, cwd, timeout=30):
    global APP_SERVER
    with APP_SERVER_LOCK:
        if APP_SERVER is not None and APP_SERVER.is_alive():
            return APP_SERVER
        if APP_SERVER is not None:
            APP_SERVER.close()
            APP_SERVER = None
        client = AppServerClient(cli, cwd=cwd)
        client.start(timeout=timeout)
        APP_SERVER = client
        return client


def close_app_server():
    global APP_SERVER
    with APP_SERVER_LOCK:
        if APP_SERVER is not None:
            APP_SERVER.close()
            APP_SERVER = None


atexit.register(close_app_server)


def _parse_git_porcelain_z(raw_bytes):
    tokens = raw_bytes.split(b"\x00")
    entries = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        code = tok[:2].decode("ascii", "replace")
        path1 = tok[3:].decode("utf-8", "replace")
        if code[0] in ("R", "C") and i < len(tokens):
            i += 1
        entries.append((code, path1))
    return entries


def capture(cmd, ws, seconds, *, tail=False, limit=65536, stderr=subprocess.DEVNULL):
    # Waiting on a process handle is bounded even when a grandchild inherits stdout.
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(cmd, cwd=ws, stdin=subprocess.DEVNULL, stdout=out, stderr=stderr,
                                start_new_session=os.name == "posix")
        try:
            proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            raise
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - limit) if tail else 0)
        return proc.returncode, out.read(limit), size > limit


def observe_git(ws, deadline):
    git = shutil.which("git")
    seconds = min(3, deadline - time.monotonic())
    if git and seconds > 0:
        try:
            rc, raw, truncated = capture([git, "--no-optional-locks", "status", "--porcelain", "-z"], ws, seconds)
            if rc == 0:
                if truncated:
                    raw = raw[:raw.rfind(b"\x00") + 1]
                return {"workspace_git_changed_files": [p for _, p in _parse_git_porcelain_z(raw)],
                        "git_status_truncated": truncated}
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"git_status_unavailable": True}


def run_verify_cmd(ws, verify_cmd, remaining_seconds):
    if remaining_seconds <= 0:
        return "verify_failed", -1, "验收截止时间已到"
    shell_cmd = (["powershell", "-NoProfile", "-NonInteractive", "-Command",
                  verify_cmd + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }"]
                 if os.name == "nt" else ["sh", "-c", verify_cmd])
    try:
        rc, raw, _ = capture(shell_cmd, ws, remaining_seconds, tail=True, limit=8192, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        return "verify_failed", -1, "验收超时"
    return ("verified" if rc == 0 else "verify_failed"), rc, "\n".join(raw.decode("utf-8", "replace").splitlines()[-25:])[-1200:]


def build_prompt(task, files_hint):
    parts = ["先读相关片段，独立查询合并执行，按缺口补读。遵守全部验收条件。无法完成时以 [BLOCKED] 开头说明。"]
    if files_hint:
        parts.append("优先查看/负责路径：" + ", ".join(files_hint))
    parts.append(task.strip())
    return "\n\n".join(parts)


def make_one_line(text, limit=MAX_BATCH_LINE_CHARS):
    clean = re.sub(r"\s+", " ", text or "").strip()
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def run_task(
    workspace,
    task,
    agent="worker",
    sandbox=None,
    files_hint=None,
    verify_cmd=None,
    session_id=None,
    model=None,
    reasoning_effort=None,
    speed=None,
    timeout_seconds=300,
    include_git=False,
    batch_verify=None,
    task_id=None,
    deadline=None,
    on_progress=None,
):
    started = time.monotonic()
    receipt = {
        "executor": "Codex app-server",
        "agent": agent,
        "status": "failed",
        "verification_status": "unverified",
        "workspace": str(workspace),
        "sandbox": sandbox or "auto",
        "model": "未确认",
        "reasoning_effort": "未确认",
        "requested_speed": "继承 CLI",
        "cli_service_tier": "未确认",
    }
    if task_id is not None:
        receipt["id"] = task_id

    locked_sid = None
    try:
        ws = validate_workspace(workspace)
        receipt["workspace"] = str(ws)

        if not isinstance(task, str) or not 0 < len(task.strip()) <= 12000:
            raise ValueError("task 必须是 1~12000 字符的非空字符串")
        if not isinstance(timeout_seconds, int) or not 30 <= timeout_seconds <= MAX_REQUEST_SECONDS:
            raise ValueError(f"timeout_seconds 必须是 30~{MAX_REQUEST_SECONDS} 之间的整数")

        eff_deadline = deadline if deadline is not None else (time.monotonic() + timeout_seconds)
        if eff_deadline - time.monotonic() <= 1:
            raise ValueError("超出共享请求截止时间，未启动 Codex")

        if files_hint is not None:
            if not isinstance(files_hint, list) or len(files_hint) > 20 or not all(isinstance(x, str) and x.strip() for x in files_hint):
                raise ValueError("files_hint 必须是最多 20 项的非空字符串列表")
            files_hint = [x.strip() for x in files_hint]
        if verify_cmd is not None:
            if not isinstance(verify_cmd, str) or len(verify_cmd.strip()) > 500:
                raise ValueError("verify_cmd 必须是 <=500 字符的字符串")
            verify_cmd = verify_cmd.strip() or None
        if session_id is not None:
            if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session_id.strip()):
                raise ValueError("session_id 格式无效")
            session_id = session_id.strip()

        exec_opts, eff_speed, eff_sandbox, dev_instructions = resolve_execution_config(
            agent, sandbox, model, reasoning_effort, speed
        )
        receipt["sandbox"] = eff_sandbox
        receipt["requested_speed"] = eff_speed or "继承 CLI"

        if session_id:
            with STATE_LOCK:
                if session_id in ACTIVE_SESSIONS:
                    raise ValueError(f"会话冲突：session_id '{session_id}' 正在被另一个请求使用")
                ACTIVE_SESSIONS.add(session_id)
                locked_sid = session_id

        cli = find_codex_cli()
        if not cli:
            raise ValueError("找不到本机 Codex CLI（codex / codex.exe / codex.cmd）")

        prompt = build_prompt(task, files_hint)
        delegated_checks = list(dict.fromkeys(c for c in (verify_cmd, batch_verify) if c))
        if delegated_checks:
            prompt += "\n以下验收由编排器自动执行一次，勿重复运行：" + " / ".join(delegated_checks)

        rem_for_codex = eff_deadline - time.monotonic()
        if rem_for_codex <= 1:
            raise ValueError("超出共享请求截止时间，未启动 Codex")

        srv = get_app_server(cli, ws, timeout=min(30, rem_for_codex))
        if session_id:
            receipt["resumed"] = True

        turn_res = srv.run_turn(
            cwd=ws,
            prompt=prompt,
            model=exec_opts["model"],
            effort=exec_opts["effort"],
            service_tier=exec_opts["service_tier"],
            sandbox=eff_sandbox,
            developer_instructions=dev_instructions,
            thread_id=session_id,
            deadline=eff_deadline,
            on_progress=on_progress,
        )
        receipt["startup_ms"] = turn_res["startup_ms"]
        receipt["codex_ms"] = turn_res["codex_ms"]
        receipt["model"] = turn_res["model"]
        receipt["reasoning_effort"] = turn_res["reasoning_effort"]
        receipt["sandbox"] = turn_res["sandbox"]
        receipt["cli_service_tier"] = turn_res["cli_service_tier"]
        if turn_res.get("thread_id"):
            receipt["session_id"] = turn_res["thread_id"]

        t_status = turn_res["status"]
        if t_status == "timeout":
            raise ValueError("Codex 超出共享请求截止时间，已请求中断当前任务")
        if t_status == "disconnected":
            diag_src = f"{turn_res.get('error') or ''}\n{srv.stderr_tail()}"
            receipt["diagnostic"] = diagnostic(diag_src)
            raise ValueError(str(turn_res.get("error") or "codex app-server 连接中断（任务已发出，不自动重跑）"))
        if t_status != "completed":
            err_detail = turn_res.get("error")
            err_msg = err_detail.get("message") if isinstance(err_detail, dict) else (str(err_detail) if err_detail else t_status)
            receipt["diagnostic"] = diagnostic(f"{err_msg}\n{srv.stderr_tail()}")
            raise ValueError(f"Codex 执行失败（状态 {t_status}，可能原因 {receipt['diagnostic']}）：{err_msg}")

        raw_reply = turn_res.get("reply", "").strip()
        if not raw_reply:
            raise ValueError("Codex 返回空回复，视为执行失败")

        receipt["full_summary"] = raw_reply
        receipt["status"] = "blocked" if raw_reply.startswith("[BLOCKED]") else "completed"

        if verify_cmd and receipt["status"] == "completed":
            if on_progress:
                on_progress({"last_action": "执行验收命令"})
            rem_for_verify = eff_deadline - time.monotonic()
            verify_start = time.monotonic()
            v_status, v_code, v_out = run_verify_cmd(ws, verify_cmd, rem_for_verify)
            receipt["verify_ms"] = round((time.monotonic() - verify_start) * 1000)
            receipt["verification_status"] = v_status
            receipt["verify_exit_code"] = v_code
            if v_out:
                receipt["verify_output"] = v_out
            if v_status == "verify_failed":
                receipt["status"] = "failed"
                receipt["error"] = f"verify_cmd 验收失败（退出码 {v_code}）"

        if include_git:
            receipt.update(observe_git(ws, eff_deadline))
    except Exception as exc:
        receipt["status"] = "failed"
        receipt["error"] = str(exc)
    finally:
        if locked_sid:
            with STATE_LOCK:
                ACTIVE_SESSIONS.discard(locked_sid)

    receipt["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return receipt


def run_batch(workspace, tasks, max_concurrency=None, timeout_seconds=480, verify_cmd=None, include_git=False, on_item=None, on_progress=None):
    t0 = time.monotonic()
    ws = validate_workspace(workspace)

    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_BATCH_TASKS:
        raise ValueError(f"tasks 必须是 1~{MAX_BATCH_TASKS} 项的列表")
    if not isinstance(timeout_seconds, int) or not 30 <= timeout_seconds <= MAX_REQUEST_SECONDS:
        raise ValueError(f"timeout_seconds 必须是 30~{MAX_REQUEST_SECONDS} 之间的整数")
    if max_concurrency is None:
        workers = len(tasks)
    elif isinstance(max_concurrency, int) and 1 <= max_concurrency <= MAX_BATCH_TASKS:
        workers = min(max_concurrency, len(tasks))
    else:
        raise ValueError(f"max_concurrency 必须是 1~{MAX_BATCH_TASKS} 之间的整数")

    if verify_cmd is not None and (not isinstance(verify_cmd, str) or not 0 < len(verify_cmd.strip()) <= 500):
        raise ValueError("批次 verify_cmd 必须是 1~500 字符")
    verify_cmd = verify_cmd.strip() if verify_cmd else None
    batch_deadline = t0 + timeout_seconds
    prepared = []
    seen_ids = set()
    allowed_item_keys = set(TASK_COMMON_PROPS) | {"id"}

    for idx, item in enumerate(tasks):
        if not isinstance(item, dict) or set(item) - allowed_item_keys or "task" not in item:
            raise ValueError(f"第 {idx + 1} 个子任务参数无效")
        item_budget = item.get("timeout_seconds", timeout_seconds)
        if type(item_budget) is not int or not 30 <= item_budget <= MAX_REQUEST_SECONDS:
            raise ValueError(f"第 {idx + 1} 项 timeout_seconds 无效")
        label = item.get("id") or f"task-{idx + 1}"
        if not isinstance(label, str) or label == "@batch":
            raise ValueError("无效或保留的任务 id")
        if label in seen_ids:
            raise ValueError(f"批次包含重复的任务 id：'{label}'")
        seen_ids.add(label)
        prepared.append((idx, label, item))

    results = [None] * len(prepared)
    details_map = {}

    def _exec_one(entry):
        idx, label, item = entry
        item_budget = item.get("timeout_seconds", timeout_seconds)
        item_deadline = min(batch_deadline, time.monotonic() + item_budget)
        rec = run_task(
            workspace=str(ws),
            task=item["task"],
            agent=item.get("agent", "worker"),
            sandbox=item.get("sandbox"),
            files_hint=item.get("files_hint"),
            verify_cmd=None if verify_cmd and str(item.get("verify_cmd", "")).strip() == verify_cmd else item.get("verify_cmd"),
            batch_verify=verify_cmd,
            session_id=item.get("session_id"),
            model=item.get("model"),
            reasoning_effort=item.get("reasoning_effort"),
            speed=item.get("speed"),
            timeout_seconds=min(item_budget, MAX_REQUEST_SECONDS),
            task_id=label,
            deadline=item_deadline,
            on_progress=(lambda patch, lbl=label: on_progress(lbl, patch)) if on_progress else None,
        )
        return idx, label, compact_receipt(rec), rec

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_exec_one, entry) for entry in prepared]
        for fut in as_completed(futures):
            idx, label, compact, detail = fut.result()
            results[idx] = compact
            details_map[label] = detail
            if on_item:
                on_item(label, detail)

    failed = sum(1 for r in results if r["status"] == "failed")
    blocked = sum(1 for r in results if r["status"] == "blocked")
    overall = "failed" if failed == len(results) else ("partial" if (failed or blocked) else "completed")

    batch_receipt = {
        "executor": "Codex app-server (batch)",
        "status": overall,
        "workspace": str(ws),
        "total": len(results),
        "concurrency": workers,
        "failed": failed,
        "blocked": blocked,
        "results": results,
        "verification_status": "unverified",
    }
    if verify_cmd and overall == "completed":
        verify_start = time.monotonic()
        status, code, output = run_verify_cmd(ws, verify_cmd, batch_deadline - verify_start)
        batch_receipt["verify_ms"] = round((time.monotonic() - verify_start) * 1000)
        batch_receipt.update(verification_status=status, verify_exit_code=code)
        details_map["@batch"] = {"verification_status": status, "verify_exit_code": code, "verify_output": output}
        if status == "verify_failed":
            batch_receipt.update(status="failed", error="批次验收失败")
    if include_git:
        batch_receipt.update(observe_git(ws, batch_deadline))
    batch_receipt["elapsed_seconds"] = round(time.monotonic() - t0, 2)
    return batch_receipt, details_map


def compact_receipt(rec):
    compact = {k: rec[k] for k in ("id", "status", "session_id", "verification_status", "verify_exit_code",
                                    "startup_ms", "elapsed_ms") if k in rec}
    compact["summary"] = make_one_line(rec.get("error") or rec.get("full_summary", ""))
    return compact


def workspace_key(path):
    return os.path.normcase(os.path.abspath(path))


def workspace_runs(workspace):
    key = workspace_key(validate_workspace(workspace))
    with STATE_LOCK:
        active = [rid for rid in IN_FLIGHT.values() if JOBS[rid]["workspace"] == key]
        recent = [rid for rid in reversed(FINISHED) if JOBS[rid]["workspace"] == key][:3]
        return {"runs": [{"run_id": rid, "status": JOBS[rid]["receipt"]["status"], "task": JOBS[rid]["label"]}
                         for rid in active + recent]}


def _init_job_progress(name, args):
    if name == TOOL_BATCH and isinstance(args.get("tasks"), list):
        items = {}
        for idx, item in enumerate(args["tasks"]):
            if isinstance(item, dict):
                label = item.get("id") if isinstance(item.get("id"), str) and item.get("id") else f"task-{idx + 1}"
                agent = item.get("agent", "worker") if isinstance(item.get("agent", "worker"), str) else "worker"
            else:
                label, agent = f"task-{idx + 1}", "worker"
            items[label] = {"id": label, "agent": agent, "status": "queued"}
        submitted = len(args["tasks"])
        mc = args.get("max_concurrency")
        meta = {"submitted": submitted, "max_concurrency": min(mc, submitted) if isinstance(mc, int) and mc >= 1 else submitted}
        return items, meta
    agent = args.get("agent", "worker") if isinstance(args.get("agent", "worker"), str) else "worker"
    return {"task": {"id": "task", "agent": agent, "status": "queued"}}, {"submitted": 1}


def progress_snapshot(job):
    items = [dict(v) for v in job["progress"].values()]
    succeeded = sum(1 for x in items if x["status"] == "completed")
    failed = sum(1 for x in items if x["status"] == "failed")
    blocked = sum(1 for x in items if x["status"] == "blocked")
    snap = {
        "submitted": job["meta"]["submitted"],
        "running": sum(1 for x in items if x["status"] == "running"),
        "queued": sum(1 for x in items if x["status"] == "queued"),
        "finished": succeeded + failed + blocked,
        "succeeded": succeeded,
        "failed": failed,
        "blocked": blocked,
        "items": items,
    }
    if "max_concurrency" in job["meta"]:
        snap["max_concurrency"] = job["meta"]["max_concurrency"]
    return snap


def submit(name, args, background):
    # Explicit defaults and Windows path spelling do not create new work.
    signature = {"include_git": False, **args, "workspace": workspace_key(args["workspace"])}
    if name == TOOL_SINGLE:
        signature.setdefault("agent", "worker")
    key = hashlib.sha256(json.dumps([name, signature], sort_keys=True, ensure_ascii=False).encode()).digest()
    with STATE_LOCK:
        run_id = IN_FLIGHT.get(key)
        if run_id:
            job = JOBS[run_id]
            owner = False
        else:
            run_id = uuid.uuid4().hex
            progress, meta = _init_job_progress(name, args)
            job = {"done": threading.Event(), "changed": threading.Condition(STATE_LOCK),
                   "receipt": {"status": "running"}, "details": {}, "progress": progress, "meta": meta}
            label = args.get("task", "")
            if name == TOOL_BATCH and isinstance(args.get("tasks"), list):
                label = ", ".join(str(t.get("id") or t.get("task", ""))[:40]
                                  for t in args["tasks"][:3] if isinstance(t, dict))
            job.update(workspace=workspace_key(args["workspace"]), label=make_one_line(str(label), 100))
            IN_FLIGHT[key] = run_id
            JOBS[run_id] = job
            owner = True

    def update_progress(label, patch):
        with STATE_LOCK:
            entry = job["progress"].get(label)
            if entry is not None and entry["status"] not in ("completed", "failed", "blocked"):
                entry.update(patch)

    def publish(label, detail):
        with job["changed"]:
            job["details"][label] = detail
            entry = job["progress"].get(label)
            if entry is not None:
                entry["status"] = detail.get("status", "completed")
                if detail.get("model") and detail["model"] != "未确认":
                    entry["model"] = detail["model"]
                entry.pop("last_action", None)
            job["changed"].notify_all()

    def execute():
        try:
            if name == TOOL_BATCH:
                receipt, details = run_batch(**args, on_item=publish, on_progress=update_progress)
            else:
                rec = run_task(**args, on_progress=lambda patch: update_progress("task", patch))
                receipt = compact_receipt(rec)
                if args.get("include_git"):
                    receipt.update({k: v for k, v in rec.items() if k.startswith(("workspace_git_", "git_status_"))})
                details = {"task": rec}
                update_progress("task", {"status": rec.get("status", "completed"), **({"model": rec["model"]} if rec.get("model") and rec["model"] != "未确认" else {})})
        except Exception as exc:
            receipt, details = {"status": "failed", "error": str(exc)}, {}
        with STATE_LOCK:
            job["details"].update(details)
            job["receipt"] = receipt
            IN_FLIGHT.pop(key)
            FINISHED.append(run_id)
            if len(FINISHED) > MAX_STORED_RUNS:
                JOBS.pop(FINISHED.pop(0))
            job["done"].set()
            job["changed"].notify_all()

    if owner:
        if background:
            try:
                threading.Thread(target=execute, daemon=False).start()
            except RuntimeError:
                with STATE_LOCK:
                    JOBS.pop(run_id)
                    IN_FLIGHT.pop(key)
                    job["receipt"] = {"status": "failed", "error": "无法创建后台线程"}
                    job["done"].set()
                    job["changed"].notify_all()
                raise
        else:
            execute()
    if not background:
        job["done"].wait()
    with STATE_LOCK:
        if job["receipt"].get("status") == "running":
            return {"run_id": run_id, "status": "running", **progress_snapshot(job)}
        return {"run_id": run_id, **job["receipt"]}


def dispatch(method, params):
    if method == "initialize":
        versions = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
        requested = params.get("protocolVersion")
        return {
            "protocolVersion": requested if requested in versions else versions[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL_SINGLE_DEF, TOOL_BATCH_DEF, TOOL_GET_RESULT_DEF]}
    if method != "tools/call":
        raise LookupError()

    name = params.get("name")
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        raise ValueError("Invalid arguments")

    if name in (TOOL_SINGLE, TOOL_BATCH):
        schema = (TOOL_SINGLE_DEF if name == TOOL_SINGLE else TOOL_BATCH_DEF)["inputSchema"]
        if set(args) - schema["properties"].keys() or not set(schema["required"]).issubset(args):
            raise ValueError("Invalid dispatch arguments")
        args = dict(args)
        background = args.pop("background", True)
        if not isinstance(background, bool) or not isinstance(args.get("include_git", False), bool):
            raise ValueError("Invalid run options")
        payload = submit(name, args, background)
    elif name == TOOL_GET_RESULT and set(args) == {"workspace"}:
        payload = workspace_runs(args["workspace"])
    elif name == TOOL_GET_RESULT:
        if "run_id" not in args or set(args) - {"run_id", "task_id", "wait_seconds", "brief"}:
            raise ValueError("Invalid result arguments")
        wait = args.get("wait_seconds", 0)
        if type(wait) is not int or not 0 <= wait <= MAX_REQUEST_SECONDS:
            raise ValueError("Invalid wait_seconds")
        if "brief" in args and ("task_id" not in args or type(args["brief"]) is not bool):
            raise ValueError("brief requires task_id")
        with STATE_LOCK:
            job = JOBS.get(args["run_id"])
        if job is None:
            payload = {"status": "not_found", "error": "任务不存在、已过期或服务已重启"}
        elif "task_id" in args:
            label = args["task_id"]
            with job["changed"]:
                job["changed"].wait_for(lambda: label in job["details"] or job["done"].is_set(), wait)
                detail = job["details"].get(label)
                if detail is None:
                    if job["done"].is_set():
                        payload = {"status": "not_found"}
                    else:
                        item_prog = job["progress"].get(label)
                        payload = dict(item_prog) if item_prog is not None else {"status": "running"}
                elif args.get("brief") and label != "@batch":
                    payload = compact_receipt(detail)
                else:
                    payload = detail
        elif not job["done"].wait(wait):
            with STATE_LOCK:
                payload = {"status": "running", **progress_snapshot(job)}
        else:
            payload = job["receipt"]
        payload = {**args, **payload}
        payload.pop("wait_seconds", None)
    else:
        raise ValueError("Unknown tool")
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": payload.get("status") in ("failed", "not_found")}


def _write_response(rid, response):
    out = {"jsonrpc": "2.0", "id": rid, **response}
    payload = (json.dumps(out, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
    with STDOUT_LOCK:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()


def _handle_message(msg):
    rid = msg.get("id")
    try:
        result = dispatch(msg["method"], msg.get("params", {}))
        response = {"result": result}
    except LookupError:
        response = {"error": {"code": -32601, "message": "Unknown method"}}
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        response = {"error": {"code": -32602, "message": str(exc)}}
    except Exception as exc:
        response = {"error": {"code": -32603, "message": f"Internal error: {exc}"}}
    _write_response(rid, response)


def main():
    active = []
    try:
        for line in sys.stdin.buffer:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError) as exc:
                _write_response(None, {"error": {"code": -32700, "message": str(exc)}})
                continue
            if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
                _write_response(None, {"error": {"code": -32600, "message": "Invalid Request"}})
                continue
            if "id" not in msg:
                continue
            if msg.get("method") == "tools/call":
                t = threading.Thread(target=_handle_message, args=(msg,), daemon=False)
                t.start()
                active = [thread for thread in active if thread.is_alive()]
                active.append(t)
            else:
                _handle_message(msg)
        for thread in active:
            thread.join()
    finally:
        close_app_server()


if __name__ == "__main__":
    main()
