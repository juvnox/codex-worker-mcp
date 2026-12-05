# Codex Worker MCP 路由

- 主 Agent 直办已定位的小改、问答和进程排查。复杂任务定位后由主 Agent 直接调用 codex_run_task / codex_run_batch 派单（不额外开启中转子代理转发），传齐目标路径、参考路径、硬约束和验收条件，源码由 Codex 深读。
- 独立任务一次 codex_run_batch 全部派发。有依赖的步骤按顺序交接。共享构建只传一次批次 verify_cmd。
- run_id 等原单，整批验收等整批，单项用 task_id、brief=true。中断或追改先接回；丢号用 codex_get_result 单传 workspace 找回。原单结束仍需改才用 session_id 传差异。
- 模型、深度、速度沿用角色配置（若本机已配置 `explorer` / `reviewer` 角色，只读检索可用 `agent="explorer"`、独立评审可用 `agent="reviewer"`，常规实现用默认 `worker`）。项目有更具体的规则时优先遵守。
