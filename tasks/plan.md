# Implementation Plan: Engineering Orchestrator

## Overview

在不改变 schema 9 和 `enterprise-web-saas-14` v1 的前提下，发布插件 0.3.0：新增 batch-1 永久岗位 `engineering-orchestrator`、模板 v2 和 `$agent-workforce:orchestrate-workforce-skills`。固定封存 Vercel Labs `find-skills` 并实现无 Node、无遥测、无自动安装的安全适配；把可选的固定版本 Graphify 运行时纳入“首切片后建图、已有图先查询、切片后更新、发布前完整本地 AST 有向重建”的受控项目地图流程。

## Architecture Decisions

- 保留历史 template ID；v2 的 15 岗人数由版本元数据和文档表达。
- alias 数组继续 append-only，批次成为独立调度维度；v1 继续严格校验原顺序。
- 不新增数据库表或 CLI。能力建议是现有持久消息上的版本化正文契约。
- 当前 Skills catalog 是“可立即调用”的唯一权威；文件扫描只表示需要重载。
- 编排、风险审批、安装和最终用户批准职责分离。
- 上游 `find-skills` 只作为非活动、可复现的第三方参考快照；活动 Skill 不执行其 `npx` 链路。
- Graphify 是导航与影响分析工具，不是需求、ADR、测试或门禁的权威来源；缺失时明确降级，不静默安装。

## Task List

### Phase 1: Template contract

- [x] Task 1: 先写 v2 模板、批次与升级 RED 测试
- [x] Task 2: 实现 v2 JSON 和后续版本批次校验
- [x] Task 3: 验证 v2 bootstrap 与 v1→v2 只新增一个岗位

### Checkpoint: Template

- [x] v1 hash 与 14 岗完全不变
- [x] v2 的 7+4+4 入职、升级、ownership DRAFT 和 fencing 测试通过

### Phase 2: Reusable Skill

- [x] Task 4: 先写元 Skill 元数据、安全边界、Graphify 生命周期与输出契约 RED 测试
- [x] Task 5: 固定 `find-skills` 快照、provenance、MIT notice，并写供应链 RED 测试
- [x] Task 6: 使用 `init_skill.py` 创建并实现 `orchestrate-workforce-skills`、受控发现适配与项目地图流程
- [x] Task 7: 让 Hook 阻断编排师安装命令，让 publisher/portable 对第二 Skill 与第三方哈希 fail closed

### Checkpoint: Skill

- [x] 两个 Skill 均通过 `quick_validate`
- [x] 缺少第二 Skill、第三方 notice 或快照哈希漂移时发布与打包明确失败
- [x] 搜索服务故障返回 `INCONCLUSIVE`，研发编排师无法执行安装/更新/删除
- [x] Graphify 空项目不运行、已有图先查询、切片后更新且结果不替代测试

### Phase 3: Public contracts and onboarding

- [x] Task 8: 更新 manage Skill 与 organization/lifecycle/architecture/CLI 协议
- [x] Task 9: 更新插件元数据、英文/中文 README、开箱 TXT 和 portable AGENTS
- [x] Task 10: 升级到插件 0.3.0，保留 schema 8→0.1.1→schema 9 兼容说明

### Checkpoint: Documentation

- [x] 新项目默认 v2；旧项目得到明确 v1→v2 升级步骤
- [x] 文档不把候选、已下载或需重载 Skill 写成当前可用

### Phase 4: Verification

- [x] Task 11: fresh-context 前向测试六类真实输入（含 skills.sh 故障与 Graphify 生命周期）
- [x] Task 12: 安全、代码质量与简化审阅
- [x] Task 13: 完整回归、确定性 ZIP、镜像发布验证与原子提交

## Risks and Mitigations

| 风险 | 影响 | 缓解 |
|---|---|---|
| 模板名仍含 14 | 用户误解 v2 人数 | 明确其为兼容性 ID；状态页显示真实 slot 数 |
| batch 与 roles 数组顺序分离 | 隐藏代码依赖旧顺序 | 只对 v2 放宽；覆盖 bootstrap/coordinator/upgrade 测试 |
| 外部 Skill 提示注入 | 执行恶意指令 | 外部内容只作数据；禁止边读边执行 |
| 原版 `find-skills` 建议全局安装 | 绕过岗位与用户批准 | 非活动快照；本地安全适配；Hook 阻断安装命令 |
| skills.sh 查询与遥测泄密 | 项目或客户信息外传 | 不运行 CLI；查询强制脱敏；只读 Web/GitHub 工具 |
| skills.sh 故障被误判为零结果 | 错过可用能力 | provider/result 双状态；故障统一 `INCONCLUSIVE` |
| Skill 存在但当前任务未加载 | 误报可用 | 四态契约；catalog 是权威；新任务重新确认 |
| 编排师越权成为审批者 | 破坏职责分离 | 无质量门禁；禁止安装、架构、安全和发布决定 |
| 推荐消息至少一次重投 | 重复任务 | 稳定 request/idempotency key；接收方幂等创建后 ACK |

## Current Status

用户已确认规格中的五项决定。实现、六类 fresh-context 前向评估、安全审阅、373 项完整压力回归、确定性 ZIP、本机镜像验证和原子提交均已完成；交付进入 GitHub v0.3.0 发布阶段。
