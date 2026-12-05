# codex-worker-mcp

> **把 Antigravity 当大脑（规划、沟通、编排），把本机 Codex CLI 当手脚（深改、并发、验证）。**
> 零第三方依赖、纯官方插件 + 标准 MCP 协议，不反代、不魔改客户端，留在 Antigravity 官方环境里直接用。

---

## 30 秒上手：复制这一句话发给 Antigravity

懒得看文档？确保本机已装好 **Python 3.11+** 和已登录的 **Codex CLI**，直接把下面这句话发给 Antigravity，让它全自动帮你装好并验证：

```text
请帮我安装并验证 Antigravity 插件 codex-worker-mcp：
1. 将仓库 https://github.com/juvnox/codex-worker-mcp.git 克隆到本机 ~/.gemini/config/plugins/codex-worker-mcp（若已存在则先确认是否更新）。
2. 检查本机 Python 3.11+ 与 Codex CLI 是否可用，并在插件目录生成对应的 mcp_config.json（timeoutSeconds 设为 600）。
3. 询问我是否把 examples/agents/ 下的 worker / explorer / reviewer 角色模板复制到 ~/.codex/agents/。
4. 运行插件自带单元测试（python -m unittest discover -s tests -v）确认环境无误，然后引导我在 Plugins 页面启用 codex-worker-mcp。
5. 启用后帮我做一次只读的 codex_run_task 连通性测试并汇报结果。
```

---

## 为什么做这个插件？

很多人在做多 Agent 协作时，往往要跳出官方 IDE，去折腾各种第三方多 Agent 框架或外部套壳工具。这个插件的初衷很简单——**不脱离 Antigravity 官方 Harness，用最克制、最合规的方式把两家优势拼在一起**：

- **各取所长（大脑 + 执行器）**：Antigravity（Gemini）的沟通体验、任务拆解、编排决策和规则把控非常顺手；把重度编码、复杂后端改动和批量独立子任务交给本机 Codex CLI 执行，相当于把“规划编排”留在 Antigravity，把“执行引擎”换成 Codex，整体交互体验与官方原生工作流高度一致。
- **零封号风险、纯标准协议**：全程运行在 Antigravity 官方插件体系内，通过标准 **stdio MCP 协议**对接本机常驻的官方 `codex app-server`（与官方 IDE 扩展同一通道）。**不做 API 反代、不魔改客户端、不绕过官方机制**，无需打开 Codex 桌面 App，也不会打断你正在用的 Codex 聊天窗口。
- **开箱即用、零依赖**：纯 Python 标准库实现，自带 `rules/AGENTS.md` 路由规则（自动约束主 Agent 直接派单、不开多余的中转子代理），装完启用即可生效。

---

## 核心特性

- **单任务直派（`codex_run_task`）**：默认 `background=true` 立即返回 `run_id`，主 Agent 可继续推进其他工作；需同步等待最终回执时显式传 `background=false`。
- **百项并发批处理（`codex_run_batch`）**：单批支持最多 **100** 个独立子任务，默认全并发启动，支持 `max_concurrency` 限流。
- **共享构建验收（`verify_cmd`）**：批次级 `verify_cmd` 在全部子任务完成后仅执行一次；与批次命令相同的子项命令自动跳过。验收日志保留末尾最多 **25 行 / 1200 字**。
- **异步等待与编号找回（`codex_get_result`）**：传 `run_id` + `wait_seconds`（最长 560 秒）服务端阻塞等待，避免高频轮询；对话中断或丢号时，单传 `workspace` 即可找回当前进程内在途任务与最近 3 条已完成回执。
- **短回执与按需取原文（`brief=true` / `task_id`）**：批次某子项提前完成时可先取精简摘要（≤180 字）；省略 `brief` 可取 Codex 最终完整回复、`session_id`、实际识别的模型参数及失败诊断（单任务 `task_id="task"`，批次验收 `task_id="@batch"`）。
- **会话续跑与多角色分流**：支持携带 `session_id` 做增量追改（内置同会话并发互斥锁）；支持按 `agent` 参数切换 `worker` / `explorer` / `reviewer` 角色配置。
- **同参复用与零侵入 Git**：同一服务进程内相同在途参数自动共用一次执行；默认不运行 Git，仅在显式传 `include_git=true` 时于收尾读取工作区状态。

---

## 环境前置

1. **Python 3.11+**（仅使用标准库，含 `tomllib`，无需 `pip install` 任何依赖）
2. **本机 Codex CLI**（支持 `codex app-server` 的版本，`codex` / `codex.exe` / `codex.cmd`）已安装并完成登录
   - 服务端会优先读取 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）中的 `CODEX_CLI_PATH`，未配置时自动从 `PATH` 查找。
3. **Antigravity**（支持 `~/.gemini/config/plugins/` 本地插件加载）

---

## 手动安装步骤（可选）

如果你更喜欢自己手动安装，按以下 3 步操作即可：

### 1. 克隆到 Antigravity 插件目录

**Windows (PowerShell)：**

```powershell
$pluginDir = Join-Path $HOME ".gemini\config\plugins\codex-worker-mcp"
git clone https://github.com/juvnox/codex-worker-mcp.git $pluginDir
```

**macOS / Linux：**

```bash
git clone https://github.com/juvnox/codex-worker-mcp.git ~/.gemini/config/plugins/codex-worker-mcp
```

### 2. 生成 `mcp_config.json`

参考仓库内的 `mcp_config.example.json`，在插件目录中生成 `mcp_config.json`（已被 `.gitignore` 忽略，避免提交本机路径）。`timeoutSeconds` 建议设为 `600`（严格大于单次最大等待 `560` 秒）。

**Windows (PowerShell 一键生成)：**

```powershell
$pluginDir = Join-Path $HOME ".gemini\config\plugins\codex-worker-mcp"
$pythonExe = (Get-Command python).Source
$serverPy  = Join-Path $pluginDir "server\codex_worker_mcp.py"

@{
  mcpServers = @{
    "codex-worker-mcp" = @{
      command        = $pythonExe
      args           = @("-B", $serverPy)
      timeoutSeconds = 600
    }
  }
} | ConvertTo-Json -Depth 5 | Set-Content -Encoding UTF8 (Join-Path $pluginDir "mcp_config.json")
```

**macOS / Linux（一键生成）：**

```bash
PLUGIN_DIR="$HOME/.gemini/config/plugins/codex-worker-mcp"
PYTHON_BIN="$(command -v python3)"
cat > "$PLUGIN_DIR/mcp_config.json" <<EOF
{
  "mcpServers": {
    "codex-worker-mcp": {
      "command": "$PYTHON_BIN",
      "args": [
        "-B",
        "$PLUGIN_DIR/server/codex_worker_mcp.py"
      ],
      "timeoutSeconds": 600
    }
  }
}
EOF
```

### 3. 在 Antigravity 中启用

打开 Antigravity 的 **Customizations / Plugins** 页面，找到 **Codex Worker MCP**（`codex-worker-mcp`）并启用。启用后将同时生效：

- MCP 工具：`codex_run_task`、`codex_run_batch`、`codex_get_result`
- 插件路由规则：`rules/AGENTS.md`（自动约束主 Agent 直派任务、不启中转子代理）

---

## 默认配置与多角色模板

`settings.json` 控制默认执行参数，留空（`null`）时自动沿用本机 Codex CLI 角色配置（`$CODEX_HOME/agents/<agent>.toml`，默认 `worker`）：

```json
{
  "defaults_from": "worker",
  "model": null,
  "reasoning_effort": null,
  "speed": null
}
```

参数优先级：**单次调用传参 > `settings.json` > 本机 `$CODEX_HOME/agents/<agent>.toml` > Codex CLI 默认值**。

- `sandbox` 默认读取角色配置的 `sandbox_mode`，未配置时默认为 `workspace-write`，无效值会报错；也可单次覆盖为 `workspace-write` 或 `read-only`。仅在可信任务中显式启用 `danger-full-access`。
- 单项与批次的 `verify_cmd` 都由服务端直接在宿主机执行，不受 Codex 沙箱限制。只传入可信命令。
- 找不到默认角色文件 `worker.toml` 时会自动回退为空配置；指定其他自定义 `agent` 名称时要求对应 `.toml` 存在。
- **作者自用推荐配置（实测最佳组合）**：
  - **Antigravity 主会话（大脑 / 编排与小改直办）**：**Gemini 4 Neon (Medium)**
  - **插件 `settings.json`**：保持 `defaults_from: "worker"` 且 `model` / `reasoning_effort` / `speed` 全留 `null`，全部交给本机 `~/.codex/agents/` 下的三套角色配置按职责切换：

| 角色 (`agent`) | 适用场景 | 作者实测模型 | 思考深度 (`model_reasoning_effort`) | 速度档 (`service_tier`) | 沙箱 (`sandbox_mode`) | 输出与执行约束 |
| --- | --- | --- | --- | --- | --- | --- |
| `worker`（默认） | 编码实现、缺陷修复、定向验证 | `gpt-6.2-sol` | `medium` | `priority` | 默认 `workspace-write`（Windows 可信项目若遇构建权限拦截可设为 `danger-full-access`） | 只跑改动直接相关验证；返回 ≤15 行摘要 |
| `explorer` | 只读代码库调研、查官方文档 | `gpt-6-luna` | `low` | `priority` | `read-only` | 沿调用链按需读、证据足够即停；返回 ≤20 行结论与位置 |
| `reviewer` | 无会话历史的独立只读评审 | `gpt-6.2-sol` | `medium` | `priority` | `read-only` | 报告前先沿调用链自证伪；只报问题，不复述正常项 |

> 说明：上面是作者本机实测压测使用的具体模型组合；如果你账号当前可用的模型 ID 不同，复制到 `~/.codex/agents/` 后直接替换成自己本机 Codex CLI / Antigravity 支持的模型即可（`examples/agents/` 模板中 `model` 默认已注释）。

---

## 典型使用场景

| 场景 | 推荐调用方式 |
| --- | --- |
| 派发单个复杂任务 | 调用 `codex_run_task`，默认立即返回 `run_id`；需同步拿最终回执时传 `background=false`。 |
| 并发处理多个独立子任务 | 一次调用 `codex_run_batch` 全部派发（最多 100 项），共享构建/测试写在批次根 `verify_cmd`。 |
| 后台等待最终结果 | 调用 `codex_get_result(run_id=..., wait_seconds=300)` 阻塞等待（最长 560 秒）。**注意：插件不会主动唤醒宿主。** |
| 提前拿单个子项结果 | 调用 `codex_get_result(run_id=..., task_id="<id>", wait_seconds=..., brief=true)`，该项完成即返短摘要；去掉 `brief` 取全文。 |
| 查看完整输出或验收日志 | 单任务用 `task_id="task"`，批次子项用 `task_id="<id>"`，批次验收日志用 `task_id="@batch"`。 |
| 中断恢复 / 丢失 `run_id` | 仅传 `codex_get_result(workspace="<绝对路径>")`，返回当前服务进程内该项目的在途任务与最近 3 条已完成回执。 |
| 完成后追加增量修改 | 携带上次返回的 `session_id` 再次调用 `codex_run_task`，仅描述增量差异。 |
| 收尾查看 Git 变更 | 显式传 `include_git=true`，仅在任务收尾读取整个工作区 `git status`（包含既有改动）。 |

---

## 实测参考：何时直办 vs 何时并发委派

在真实 Antigravity 主会话与本机 Codex Worker 的对照压测中（每种方式跑 2 轮取中位数，总输入 token 含缓存，委派组计入主会话与全部 worker，且耗时已计入偶发漏项的补改与完整验收）：

| 同一项工作 | 主会话直办 | 委派 Codex | 总输入 token（直办 / 委派） |
| --- | ---: | ---: | ---: |
| 改一个已定位的按钮 | **10.5 秒** | 单路 24.7 秒 | **12.2k** / 47.5k |
| 改一个被 4 页共用的组件 | **12.6 秒** | 单路 24.6 秒 | **12.3k** / 46.2k |
| 4 个模块，各修 1 处已知小问题 | **17.5 秒** | 4 路 22.6 秒 | **12.7k** / 116.9k |
| 4 个复杂区域（16 文件、28 处目标改动） | 48.6 秒 | 2 路 42.1 秒；**4 路 32.9 秒** | **18.1k** / 83.8k / 129.4k |

- **使用建议**：已定位的局部小改、单处共用组件或少量已知小修，主会话直办更快也更省 token；当有**多个复杂独立区域同时大改、全站未知问题排查**且看重交付速度时，再派多路 Codex 并发——4 路并发可节省约 **32%** 端到端耗时，同时将主会话输出从 **6.7k 降至 2.6k**（代价是各 worker 独立建上下文带来更高的总输入 token）。
- **常驻 `app-server` 后端实测**：同提示、同角色配置每组 3 轮对照下，常驻 `codex app-server` 相比冷启 `codex exec`，新任务中位耗时快约 **1.76 倍**（11.2s → 6.3s），会话续跑快约 **6.57 倍**（8.4s → 1.3s）。

---

## MCP 工具参数速查

### 1. `codex_run_task`

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `workspace` | `string` | 是 | — | 目标项目根目录绝对路径（不允许磁盘根目录） |
| `task` | `string` | 是 | — | 任务目标、硬约束与验收条件（1~12000 字符） |
| `background` | `boolean` | 否 | `true` | `true` 立即返回 `run_id`；`false` 阻塞至完成 |
| `include_git` | `boolean` | 否 | `false` | 收尾是否读取工作区 Git 变更文件列表 |
| `agent` | `string` | 否 | `"worker"` | 本机 Codex 角色名（对应 `agents/<agent>.toml`） |
| `sandbox` | `string` | 否 | 继承角色/默认 | `danger-full-access` / `workspace-write` / `read-only` |
| `files_hint` | `string[]` | 否 | — | 优先查看或负责的文件路径提示（最多 20 项） |
| `verify_cmd` | `string` | 否 | — | Codex 成功后由服务端自动执行的验收命令（≤500 字符） |
| `session_id` | `string` | 否 | — | 续跑指定 Codex 会话（仅用于已结束任务的增量追改） |
| `model` | `string` | 否 | 继承配置 | 显式覆盖模型 ID |
| `reasoning_effort` | `string` | 否 | 继承配置 | `low` / `medium` / `high` / `xhigh` / `max` / `ultra` |
| `speed` | `string` | 否 | 继承配置 | `standard` / `fast` / `ultrafast` |
| `timeout_seconds` | `integer` | 否 | `300` | Codex + 验收共享总时间预算（30~560 秒） |

### 2. `codex_run_batch`

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `workspace` | `string` | 是 | — | 目标项目根目录绝对路径 |
| `tasks` | `object[]` | 是 | — | 子任务列表（1~100 项）；每项必填 `task`，可选 `id`（不可为 `@batch`）及 `codex_run_task` 的各单任务字段 |
| `background` | `boolean` | 否 | `true` | `true` 立即返回 `run_id`；`false` 等待整批结束 |
| `include_git` | `boolean` | 否 | `false` | 整批收尾是否读取工作区 Git 状态 |
| `verify_cmd` | `string` | 否 | — | 全部子任务成功后仅执行一次的共享验收命令 |
| `max_concurrency` | `integer` | 否 | `len(tasks)` | 最大并发数（1~100） |
| `timeout_seconds` | `integer` | 否 | `480` | 整批共享截止时间预算（30~560 秒） |

### 3. `codex_get_result`

| 参数 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `run_id` | `string` | 条件必填 | — | 任务或批次编号（与单传 `workspace` 二选一） |
| `workspace` | `string` | 条件必填 | — | 单独传入时，返回该工作区的在途任务及最近 3 条已完成回执 |
| `wait_seconds` | `integer` | 否 | `0` | 最长阻塞等待秒数（0~560） |
| `task_id` | `string` | 否 | — | 取单项详情：单任务传 `"task"`，批次子项传子项 `id`，批次验收传 `"@batch"` |
| `brief` | `boolean` | 否 | `false` | 须与 `task_id` 同传；`true` 返回精简摘要，且可在整批完成前提前返回 |

---

## 回执、耗时与运行边界

- **状态保留**：MCP 服务进程在内存中保留最近 **32** 个已完成任务或批次；进程重启会清空内存回执，请在同一服务实例内通过 `run_id` 读取结果。
- **不主动唤醒宿主**：后台任务完成后不会主动推送事件，需由主 Agent 调用 `codex_get_result` 等待或查询。
- **同参去重**：同一服务进程内，规范化路径与默认参数完全一致的在途请求会复用同一执行实例；任务完成后再次派发才会启动新执行。
- **耗时口径**：
  - `startup_ms`：服务端进入单个子任务到 `turn/start` 发出的耗时（不含宿主排队）。
  - `codex_ms`：常驻 `codex app-server` 执行该轮任务的耗时（单任务详情）。
  - `verify_ms`：服务端执行 `verify_cmd` 的耗时（单任务详情 / 批次共享验收）。
  - `elapsed_ms`：单个子任务含验收的总耗时（不含宿主排队）。
- **并发、超时与断线边界**：实际吞吐受本机资源与上游模型配额限制；任务超时时向 `app-server` 发送 `turn/interrupt` 中断当前任务而不影响同进程其他并发任务，验收命令超时会终止整个进程树（Windows 使用 `taskkill /F /T`，POSIX 终止独立进程组）。已发出的任务若遇 `app-server` 断线将直接报失败，**绝不自动重跑**，防止写任务产生重复副作用。

---

## 项目结构

```text
codex-worker-mcp/
├── plugin.json               # Antigravity 插件清单
├── mcp_config.example.json   # MCP 服务接入配置模板
├── settings.json             # 默认执行参数与角色继承配置
├── rules/
│   └── AGENTS.md             # Antigravity 主 Agent 路由规则
├── examples/
│   └── agents/
│       ├── worker.toml       # 可选：实现与验证角色模板
│       ├── explorer.toml     # 可选：只读检索与调研角色模板
│       └── reviewer.toml     # 可选：独立只读评审角色模板
├── server/
│   └── codex_worker_mcp.py   # 零依赖 stdio MCP 服务端
├── tests/
│   └── test_codex_worker.py  # 单元测试（unittest）
├── LICENSE                   # MIT License
└── README.md
```

---

## 本地验证与测试

在仓库根目录运行标准库 `unittest`（无需安装 pytest，不调用外部 Codex API）：

```bash
python -m unittest discover -s tests -v
```

---

## 社区与致谢

感谢 [LINUX DO](https://linux.do) 社区的交流与支持，欢迎在社区与仓库 Issue 中反馈使用体验与改进建议。

- 特别感谢 [Enze](https://linux.do/u/enze) 指出 `codex exec` 的风控与 UA 兼容性问题，并推荐参考官方 `openai/codex-plugin-cc` 切换至 `codex app-server` 架构（已于 `v2.0.0` 完整落地）。

---

## License

[MIT](./LICENSE)
