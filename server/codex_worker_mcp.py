"""Local Codex CLI dispatcher for Antigravity (stdio MCP)."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_FILE = PLUGIN_ROOT / "settings.json"
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
SPEED_TIERS = {"standard": "default", "fast": "priority", "ultrafast": "ultrafast"}
SANDBOXES = ("danger-full-access", "workspace-write", "read-only")

TOOL_SINGLE = "codex_run_task"
TOOL_BATCH = "codex_run_batch"
TOOL_GET_RESULT = "codex_get_result"

MAX_BATCH_TASKS = 100
MAX_REQUEST_SECONDS = 560  # Strictly below MCP timeoutSeconds=600
MAX_BATCH_LINE_CHARS = 180
MAX_STORED_RUNS = 32

STDOUT_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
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
            m = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+codex\.exe)['\"]", cfg.read_text("utf-8-sig", errors="replace"), re.I)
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


def banner_value(log, field):
    header = re.search(r"(?ms)^OpenAI Codex [^\n]*\n-{4,}\r?\n(.*?)^-{4,}\r?$", log)
    m = re.search(r"(?m)^" + re.escape(field) + r":[ \t]*([^\r\n]+)", header[1]) if header else None
    return m[1].strip() if m else "未确认"


def diagnostic(log):
    patterns = [
        ("文件系统只读", r"read-only file system|EROFS"),
        ("账户或额度", r"unauthorized|quota|usage limit|429 too many|please log in"),
        ("Windows 权限", r"access is denied|permission denied|os error 5|EPERM|EACCES|拒绝访问"),
        ("网络连接", r"connect|transport|dns|network|proxy|TLS"),
        ("启动路径", r"cannot find|not recognized|not found|不是内部|找不到"),
        ("配置或沙箱", r"sandbox|config|provisioning"),
        ("会话不存在", r"no session|session.*not found|could not find session"),
    ]
    return next((label for label, pattern in patterns if re.search(pattern, log, re.I)), "未知")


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

    flags = []
    if eff_model is not None:
        if not isinstance(eff_model, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", eff_model):
            raise ValueError("请使用实际模型 ID，例如 gpt-5-codex")
        flags.extend(["--model", eff_model])
    if eff_effort is not None:
        if eff_effort not in EFFORTS:
            raise ValueError("思考深度可选 " + ", ".join(EFFORTS))
        flags.extend(["-c", "model_reasoning_effort=" + eff_effort])
    if eff_speed is not None:
        if not isinstance(eff_speed, str) or eff_speed not in SPEED_TIERS:
            raise ValueError("速度可选 " + ", ".join(SPEED_TIERS))
        flags.extend(["-c", "service_tier=" + SPEED_TIERS[eff_speed]])

    dev_instructions = str(profile.get("developer_instructions") or "").strip()
    return flags, eff_speed, eff_sandbox, dev_instructions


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


def build_prompt(dev_instructions, task, files_hint):
    parts = []
    if dev_instructions:
        parts.append(dev_instructions)
    parts.append("先读相关片段，独立查询合并执行，按缺口补读。遵守全部验收条件。无法完成时以 [BLOCKED] 开头说明。")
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
):
    started = time.monotonic()
    receipt = {
        "executor": "Codex CLI",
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

        flags, eff_speed, eff_sandbox, dev_instructions = resolve_execution_config(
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

        prompt = build_prompt(dev_instructions, task, files_hint)

        delegated_checks = list(dict.fromkeys(c for c in (verify_cmd, batch_verify) if c))
        if delegated_checks:
            prompt += "\n以下验收由编排器自动执行一次，勿重复运行：" + " / ".join(delegated_checks)
        with tempfile.TemporaryDirectory() as tmp:
            last_file = Path(tmp) / "last.txt"
            if session_id:
                sb_flags = (
                    ["--dangerously-bypass-approvals-and-sandbox"]
                    if eff_sandbox == "danger-full-access"
                    else ["-c", f"sandbox_mode={eff_sandbox}"]
                )
                cmd = [
                    cli, "exec", "resume", *flags, *sb_flags,
                    "--skip-git-repo-check",
                    "-o", str(last_file),
                    session_id,
                    "-",
                ]
                receipt["resumed"] = True
            else:
                sb_flags = (
                    ["--dangerously-bypass-approvals-and-sandbox"]
                    if eff_sandbox == "danger-full-access"
                    else ["--sandbox", eff_sandbox]
                )
                cmd = [
                    cli, "exec", *flags, *sb_flags,
                    "-C", str(ws),
                    "--skip-git-repo-check",
                    "--color", "never",
                    "-o", str(last_file),
                    "-",
                ]

            rem_for_codex = eff_deadline - time.monotonic()
            if rem_for_codex <= 1:
                raise ValueError("超出共享请求截止时间，未启动 Codex")

            with tempfile.TemporaryFile() as stderr_file, tempfile.TemporaryFile() as prompt_file:
                prompt_file.write(prompt.encode("utf-8"))
                prompt_file.seek(0)
                proc = subprocess.Popen(
                    cmd, cwd=ws, stdin=prompt_file, stdout=subprocess.DEVNULL, stderr=stderr_file,
                    start_new_session=os.name == "posix",
                )
                spawned = time.monotonic()
                receipt["startup_ms"] = round((spawned - started) * 1000)
                try:
                    proc.wait(timeout=rem_for_codex)
                except subprocess.TimeoutExpired:
                    kill_process_tree(proc)
                    stderr_file.seek(0)
                    log = stderr_file.read(8000).decode("utf-8", "replace")
                    receipt["model"] = banner_value(log, "model")
                    receipt["reasoning_effort"] = banner_value(log, "reasoning effort")
                    receipt["cli_service_tier"] = banner_value(log, "service tier")
                    raise ValueError("Codex 超出共享请求截止时间，已尝试终止任务进程")
                finally:
                    receipt["codex_ms"] = round((time.monotonic() - spawned) * 1000)

                stderr_file.seek(0)
                log = stderr_file.read(8000).decode("utf-8", "replace")
                receipt["model"] = banner_value(log, "model")
                receipt["reasoning_effort"] = banner_value(log, "reasoning effort")
                receipt["cli_service_tier"] = banner_value(log, "service tier")
                sid = banner_value(log, "session id")
                if sid != "未确认":
                    receipt["session_id"] = sid
                receipt["cli_exit_code"] = proc.returncode
                if proc.returncode:
                    receipt["diagnostic"] = diagnostic(log)
                    raise ValueError(f"Codex 执行失败（退出码 {proc.returncode}，可能原因 {receipt['diagnostic']}）")

            if not last_file.is_file():
                raise ValueError("Codex 未生成最终回复文件")

            raw_reply = last_file.read_text(encoding="utf-8", errors="replace").strip()
            if not raw_reply:
                raise ValueError("Codex 返回空回复，视为执行失败")

            receipt["full_summary"] = raw_reply
            receipt["status"] = "blocked" if raw_reply.startswith("[BLOCKED]") else "completed"

            if verify_cmd and receipt["status"] == "completed":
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


def run_batch(workspace, tasks, max_concurrency=None, timeout_seconds=480, verify_cmd=None, include_git=False, on_item=None):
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
        "executor": "Codex CLI (batch)",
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
            job = {"done": threading.Event(), "changed": threading.Condition(STATE_LOCK),
                   "receipt": {"status": "running"}, "details": {}}
            label = args.get("task", "")
            if name == TOOL_BATCH and isinstance(args.get("tasks"), list):
                label = ", ".join(str(t.get("id") or t.get("task", ""))[:40]
                                  for t in args["tasks"][:3] if isinstance(t, dict))
            job.update(workspace=workspace_key(args["workspace"]), label=make_one_line(str(label), 100))
            IN_FLIGHT[key] = run_id
            JOBS[run_id] = job
            owner = True

    def publish(label, detail):
        with job["changed"]:
            job["details"][label] = detail
            job["changed"].notify_all()

    def execute():
        try:
            if name == TOOL_BATCH:
                receipt, details = run_batch(**args, on_item=publish)
            else:
                rec = run_task(**args)
                receipt = compact_receipt(rec)
                if args.get("include_git"):
                    receipt.update({k: v for k, v in rec.items() if k.startswith(("workspace_git_", "git_status_"))})
                details = {"task": rec}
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
    return {"run_id": run_id, **job["receipt"]}


def dispatch(method, params):
    if method == "initialize":
        versions = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
        requested = params.get("protocolVersion")
        return {
            "protocolVersion": requested if requested in versions else versions[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "codex-worker-mcp", "version": "1.7.0"},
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
                    payload = {"status": "not_found"} if job["done"].is_set() else {"status": "running"}
                elif args.get("brief") and label != "@batch":
                    payload = compact_receipt(detail)
                else:
                    payload = detail
        elif not job["done"].wait(wait):
            payload = {"status": "running"}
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


if __name__ == "__main__":
    main()
