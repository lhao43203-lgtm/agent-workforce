# Agent Workforce

本项目使用 `$agent-workforce:manage-agent-workforce` 管理长期职能 Agent。这是全新项目，不是旧设备迁移项目。

- 永久岗位根任务在实质工作前必须调用 `$agent-workforce:manage-agent-workforce`。
- 如果 `.agent-workforce/` 不存在，先以 `auto` 模式执行 `init`，随后立即运行 `doctor`。
- 本项目不得执行 `device prepare` 或 `device claim`，除非用户以后明确启动旧项目离线迁移。
- 每个永久岗位只能由一个独立根任务承载；不得使用 fork 或临时 subagent 承载永久岗位。
- 岗位跨代保留稳定 `role_id`；每代员工使用新的 `employee_id`。
- 所有任务必须登记在统一任务表中，并持续保存状态、检查点、产物和验证结果。
- Agent 之间只按规范 `role_id` 发送消息；别名仅用于输入解析。
- 不得直接编辑 SQLite、生成视图、交接文件、档案或发布 manifest。
- 临时 subagent 只能通过父任务网关参与工作，不得直接调用 Workforce CLI。
- 收到 `STALE_EMPLOYEE`、旧 routing epoch、旧任务版本或旧 attempt token 后立即停止相应写入。
- 历史档案只供显式、带理由的审计，不得作为新人接岗上下文。
- 不得在任务、消息、交接、档案或用户可见答复中保存或回显 session capability、claim token 或 transfer token。
