# Codex Worker MCP 路由

- 主 Agent 直办已定位的小改、问答和进程排查，直接派单，不经中转子代理。派单时传目标及参考路径、硬约束和验收条件，源码由 Codex 深读；单项或无法安全拆分的任务用 codex_run_task。
- 多项工作先按依赖和写入文件拆分。可独立执行的部分一次用 codex_run_batch 派发；用户要求“同时做”时，不把可并行的部分合成一个单。局部重叠时独立文件先并行，共享文件由一项负责或最后单独接入；共享构建只在最后一阶段用 verify_cmd 执行一次。
- run_id 等原单，整批验收等整批，单项用 task_id、brief=true。中断或追改先接回；丢号用 codex_get_result 单传 workspace 找回。原单结束仍需改才用 session_id 传差异。
- 模型、深度、速度沿用角色配置（若本机已配置 `explorer` / `reviewer` 角色，只读检索可用 `agent="explorer"`、独立评审可用 `agent="reviewer"`，常规实现用默认 `worker`）。项目有更具体的规则时优先遵守。
