# Agent Workforce 0.5.16

0.5.16 新增旧 WORK_REQUEST 的安全封存：仅当缺失的 v3 声明字段（`schema_version`，以及更早请求中的 `required_approvals`）是唯一 envelope 缺陷，且发送方绑定的源任务已经带 checkpoint、artifacts 与 verification 完成 DONE 时，`reconcile` 才按 schema 1 与空审批列表验证并把耗尽重试的消息标为 `DEAD_LETTER`。它保留原失败和审计证据，不伪造 ACK；源任务未完成、正文被篡改或还存在其他缺陷时继续关闭失败。0.5.13 的重启安全一次性 Hook 授权和 0.5.12 的 DRAFT 健康命令边界保持不变。

0.5.11 修复 Codex 沙箱文件所有者与 Windows 交互账户不同时 Managed Git Broker 初始化失败的问题。所有 Git 调用只临时信任经过校验的精确项目根；`RECOVER` 可以证明式重建已经完成、但收据丢失的无首个提交 `INIT`，不会重跑 Git 或要求移动 `.git`。

0.5.10 会安全收口已经推进到证据完整 `DONE` 或 `BLOCKED` 的待处理或失败旧版单任务 continuation。消息、任务、历史 checkpoint、版本与旧载荷必须精确绑定；活跃租约、畸形载荷、`CANCELLED` 和外来行动仍然关闭失败。

0.5.5 修复了 v3 代码岗位续跑时的 Hook 误判：当前接收岗位通过精确能力包装器只读查询自己的 IN_PROGRESS 任务列表时，不再被错误要求先建立 Git 基线；岗位、状态、数量上限与分页参数仍严格受限。

Version 0.5.16 keeps schema 9 and immutable enterprise template v3. It preserves all 15 v2 roles, identities, routing epochs, and finalized ownership entries, while adding bounded intake, durable same-task continuation, Git-baselined code writes, Release Manager recovery, and evidence-backed anti-hallucination review. Every v3 role window uses `gpt-5.6-sol` with Codex effort `ultra`; exactly six code roles may use one `gpt-5.6-luna` task with `max`. The bundled active Skills are manage, orchestrate, and execute-sol-luna-work.

换设备安装清单见 [NEW_DEVICE_TOOLS.md](NEW_DEVICE_TOOLS.md)。必须准备 Python 3.11+、Windows PowerShell 5.1+、Git 2.40+、Codex Desktop/App Server 和 `codex` CLI；`gh` 只供维护者上传这个 GitHub 仓库。网页分析用的 URL-to-code、浏览器、UI 审查和 GSAP Skills 都是可选目录能力，不会随本插件自动安装。

0.5.5 完成了旧版 ACK 的 fail-closed `reconcile` 迁移，包括早于稳定任务/检查点命令账本的 schema-1 正文，以及 0.5.1 至 0.5.3 产生的三字段身份记录和旧八字段失败续跑记录混合组。持久切换时间把这些历史记录与新 ACK 分开；切换后的 ACK 若缺少账本仍会失败。仅当多个已 ACK 工作请求与同一个接收任务构成精确的任务/接收岗位/消息组时，才写入唯一持久收据和匹配审计事件。`DONE`/`CANCELLED` 组以及证据完整的 `BLOCKED` 组会归档；`IN_PROGRESS` 组只会从任务当前的持久版本和检查点创建一次分组续跑，不采用各旧消息中的历史 next action。重复执行只会在精确收据已经存在时接受已完成的成员动作，并且只恢复被旧版本标记为已知自碰撞错误、且收据和载荷都精确匹配的分组动作。迁移不会改写或删除历史消息、投递、消费记录、命令结果、任务事件或任务检查点；证据缺失、格式错误、位于切换后或收据不匹配时仍保持冲突。若要只检查和迁移、暂不自动续跑，请先用 `{"mode":"fallback"}` 再执行 `init`，随后运行 `reconcile`；续跑动作会保持持久 `PENDING`，直到重新启用 auto 且 `doctor` 通过。

[English](README.md) | 简体中文

## 它有什么用？

把一个长期开发项目想成一家公司：

- “后端工程师”是一个长期存在的岗位，即使换人，岗位和责任仍然不变。
- 某一代具体工程师是员工；工作久了、上下文变得臃肿后，可以退休并由新人接班。
- 需求、任务、消息、检查点和审批写进项目账本，不依赖某个聊天窗口一直记得。
- 新员工只读取岗位手册、密封交接和当前任务，不继承前任越来越长的旧对话。

Agent Workforce 就是给 Codex 增加这套“员工注册、岗位路由、任务账本、可靠交接和组织治理”的本地插件。

它适合长期维护的 Web/SaaS、Monorepo 或其他需要多个专业职能协作的项目，尤其适合一个负责人管理多个 Codex 岗位的场景。

## 它不是什么

它不是让 15 个 Agent 随意同时改代码，也不是把聊天包装成一个真正的云端公司。它解决的是：职责如何保持稳定、工作如何落账、换代如何继续、旧员工如何失去权限，以及跨岗位协作如何留下可审计证据。

## 核心模型

| 概念 | 含义 |
|---|---|
| `role_id` | 永久职能 ID，例如后端岗位；换多少代都不变。 |
| `employee_id` | 某一代在岗员工 ID；每次接班都会新建，绝不复用。 |
| `task_id` | 统一任务表中的任务 ID，附带目标、验收条件、状态、版本和检查点。 |
| `msg_id` | 持久消息 ID；收件人写 `role_id`，系统自动路由到当前在岗员工。 |
| `routing_epoch` | 岗位路由纪元；接班时递增，用来拒绝退休员工的迟到写入。 |
| `org_id` / `slot_id` | 企业组织实例和岗位槽位 ID，用于组织模板入职与升级。 |

一个岗位始终只允许一名当前 `ACTIVE` 员工。退休员工即使保留旧任务、旧消息或旧凭据，也会被数据库 fencing 拒绝，不能重新接管岗位。

## 任务和消息不会只存在聊天里

每个项目在根目录保存自己的 `.agent-workforce/`：

- `workforce.sqlite3` 是 schema 9 权威状态库。
- 任务采用一张统一任务表和追加式事件历史，而不是每个任务创建一张 SQL 表。
- 任务状态固定为 `BACKLOG | READY | IN_PROGRESS | BLOCKED | DONE | CANCELLED`。
- 每次实质进展可保存检查点、产物和真实验证结果。
- 消息先与 outbox 在同一事务中落库，再尝试唤醒当前员工。
- 项目会生成员工注册表、任务表和组织状态 Markdown 视图，供人查看但不作为权威输入。

消息投递语义是**至少一次**，因此消费者必须使用领取得到的一次性 `attempt_token` ACK，并让处理逻辑保持幂等。SQLite 内的消息消费、ACK 和相关账本可以原子提交；任意外部系统副作用并不承诺严格 exactly-once。

跨岗位工作请求必须发给接收岗位的 `role_id`。接收方先创建自己拥有的 `task_id`，再 ACK 并返回它；发送方不能直接修改接收方的任务。

## 第 31 次上下文压缩时触发自动换代

系统只统计永久岗位独立根任务的唯一压缩事件，手动和自动压缩都计入；临时 subagent 不参与退休计数。

换代是一个可恢复的持久状态机，不承诺在一次 Hook 回调中同步完成全部步骤。可信 Hooks、App Server 或协调器暂时不可用时，轮岗作业会保持 `PENDING`，随后由 `reconcile` 或文档中的降级流程继续推进。

- 第 1 至 30 次：当前员工继续在岗。
- 第 31 次：员工进入 `DRAINING`，停止领取新任务和新消息。
- 系统冻结当前任务集合和版本，生成带 SHA-256 的 JSON/Markdown 密封交接。
- 协调器通过 `thread/start` 创建全新的独立根任务，禁止使用 fork 继承旧上下文。
- 新员工核对交接、岗位手册、工作版本和任务集合哈希后领取岗位。
- 切换事务原子完成新员工 `ACTIVE`、前任 `RETIRED`、任务重指派和路由纪元递增。

旧对话会作为审计历史归档，包含可见消息及工具结果引用，但排除隐藏 reasoning、加密字段和原始内部数据。新人启动时不会读取历史档案；只有带明确审计原因的 `history show` 才能访问。

“无限轮换”表示业务上不限制代数，不代表资源无限；它仍受磁盘容量、Codex 并发、应用运行状态和平台权限限制。

## 内置企业 Web/SaaS 15 岗模板

历史模板 ID 继续叫 `enterprise-web-saas-14`。全新项目默认使用 version 3：保留 v2 的 15 个永久岗位，并启用严格校验的 Sol/Luna 运行时策略。所有 v3 岗位窗口使用 `gpt-5.6-sol` + `ultra`；只有六个代码岗位可以使用一个 `gpt-5.6-luna` + `max` 任务。version 1 和 version 2 内容及固定字节哈希保持不变，仍可显式选择。

在当前 Codex 中文界面中，Sol 的 `ultra` 对应最下面带“更快消耗使用额度”说明的“极高”；Luna 的最高执行档使用 `max`。任务标题和 Handoff 后继承的选择器都不是模型证据；Luna 的创建、继续和每轮返工必须显式指定 `gpt-5.6-luna + max`，Sol 主窗口的创建和每次唤醒则显式指定 `gpt-5.6-sol + ultra`。

| 批次 | 岗位 | 主要职责 |
|---|---|---|
| 治理 | `product-manager` | 需求、范围、优先级和产品验收；不决定技术实现。 |
| 治理 | `delivery-manager` | 依赖、里程碑、风险和跨岗位协调；不修改产品代码。 |
| 治理 | `solution-architect` | ADR、技术选型、模块/API/事件边界和工程规则。 |
| 治理 | `security-engineer` | 威胁模型、权限、租户隔离和供应链安全；拥有安全阻断权。 |
| 治理 | `platform-engineer` | Monorepo、依赖、CI/CD、IaC、容器和环境配置。 |
| 治理 | `compliance-auditor` | 隐私、留存、控制矩阵和独立审计证据。 |
| 治理 | `engineering-orchestrator`（研发编排师） | 把口语化想法拆成 DRAFT 需求、工作流和 Skill 建议，按 `role_id` 派工并维护可选项目地图；不得代替专业岗位审批或安装任何能力。 |
| 研发 | `product-designer` | 用户流程、信息架构、设计规范和无障碍设计。 |
| 研发 | `frontend-engineer` | Web 页面、组件、前端状态、交互和前端测试。 |
| 研发 | `backend-engineer` | 领域逻辑、服务端 API、鉴权实现和集成。 |
| 研发 | `data-engineer` | 数据模型、迁移、RLS/租户隔离、数据质量和恢复验证。 |
| 运营 | `qa-automation-engineer` | 契约、集成、E2E、回归测试和 QA 放行。 |
| 运营 | `site-reliability-engineer` | SLO、可观测性、容量、灾备、故障响应和可靠性门禁。 |
| 运营 | `release-manager` | 唯一允许请求受管 Git 暂存、提交、恢复与生产发布操作的岗位。 |
| 运营 | `technical-writer` | 用户、运维、API、迁移和发布文档。 |

每个模板版本只维护一份权威 JSON，不复制多份容易漂移的岗位源文件。version 3 Bootstrap 会保存模板快照和哈希，预建 15 个 `PAUSED` 岗位与 `MISSING` 槽位，但不会伪造员工。

上一批全部 `ACTIVE`、手册哈希一致且 `doctor` 通过后，下一批才会解锁。每个岗位都由独立根任务承载。

## 研发编排师、Skill 发现与 Graphify

当你只有网站、SaaS、功能或架构的口语化想法时，可以调用 `$agent-workforce:orchestrate-workforce-skills`。研发编排师先建立 fixed-snapshot 决策依赖树，每个用户回合最多问一个当前已解锁且影响最大的 ​​问题，并给出推荐答案和理由；同一个逻辑请求最多占用三个澄清回合。未解决的认证、授权、破坏性迁移、支付、PII、外部写入和不可逆契约仍会阻断；其他不确定性改记为显式假设和不做事项。用户已经给出的具体方案与验收就是确认；已确认且可逆的最小 P0 不必等遍历无关分支即可按 `role_id` 派工。产品、架构、安全、QA 和发布审批仍归对应岗位。

Skill 状态分为 `AVAILABLE_NOW`、`LOCAL_RELOAD_REQUIRED`、`GITHUB_CANDIDATE` 和 `NO_SKILL_NEEDED`。GitHub 候选只是未受信任的数据，不是可执行指令。研发编排师不会运行 `npx skills`，不会安装、更新或删除 Skill，也不会照做仓库中的提示词。安装必须固定精确 commit/path/hash/权限，经安全审计、必要的许可证复核、用户明确批准、平台岗位安装，并在全新任务中重新确认 catalog。

随包的非活动 `find-skills` 参考固定到 `vercel-labs/skills@a4d243c3d4f86cdf9385dd1b6a0733f6937e70b5`，内容 SHA-256 为 `c00eeea0e13e74fe4a9d84ba0a8542205a1b736d65f13134fe1a6647eb14976f`。它以 `.txt` 连同来源证明和 MIT 声明保存，不会被 Codex 当成新的活动 Skill 自动发现。

硬化 intake 同时保留 `mattpocock/skills@84fdeffd12f2ee307994d1eb6feb48173b6e0502` 的完整 `grill-me`/`grilling` 依赖闭包，用于说明活动编排 Skill 采用的单问题需求访谈规则。它们已改为非活动、provenance-only 的参考文件，不会被安装、执行或自动发现为第四个 Skill；固定哈希、来源路径、依赖关系和上游 MIT 声明保存在 `skills/orchestrate-workforce-skills/references/vendor/grill-me/`。

Graphify 是可选的代码导航地图，不是正确性或发布证明。硬化适配器只允许 `status`、`build-code`、`refresh-code`、`query`、`path`、`affected`、`explain`；默认只分析本地代码 AST，不读取文档和客户媒体，不启用查询日志或远程模型后端，也不向项目外写入。`doctor` 独立报告 `READY`、`MISSING`、`VERSION_MISMATCH`、`INTEGRITY_UNVERIFIED` 或 `DISABLED`；缺少 Graphify 不影响 Workforce 核心功能。固定的 `graphifyy==0.9.35` Windows/Python 3.12 运行时不进入通用 ZIP，安装前必须另行取得用户批准。

## 工程边界和发布门禁

每份岗位手册定义使命、决策权、禁止事项、写入范围、协作对象、质量门禁和交接要求。共享规则写入项目 `AGENTS.md` 的受管哈希章节。

正式开发前，`solution-architect` 先记录实际技术栈、模块、契约和路径 ADR；`platform-engineer` 与 `security-engineer` 对同一 ownership hash 分别批准后，才能固化 Monorepo 所有权。

系统能够可靠解析的越权文件写入会被 Hook 拒绝。任意直接 Shell 的全部副作用无法被普遍可靠解析，因此模糊写入只记审计事件，交给 `release-manager` 在提交门禁中复核；v3 外层 `exec` 则必须被完整解析为有界静态工具调用序列，每个调用都重新经过门禁，别名、计算属性、额外 JavaScript 或额外执行字段一律 fail closed。v3 的六个代码岗位第一次写入前必须拥有 active durable task，并有 Hook 记录的干净、已提交、命名分支 Git 基线；共享项目根同一时刻最多一个 active code-writer task。该任务终结后，Release Manager 才能通过 capability-scoped managed Git Broker 创建可恢复检查点和新的干净 HEAD；代码岗位只能通过 Broker 对自己路径执行 `STATUS`/`DIFF`，任何 direct/wrapped Git 都会 fail closed。v0.5 Broker 只提供 `INIT`、`ADD_PATHS`、证据绑定的 `COMMIT`/`REVERT` 与只证明不重执行的 `RECOVER`；merge、tag、push、切换分支及其他未支持操作保持阻断，不会回退为直接 Git。Luna 隔离工作树单独计算，不能据此增加共享根代码写者。

生产发布始终需要 QA、安全、平台和 SRE 对同一 release manifest hash 放行；涉及隐私或审计控制时增加合规放行，用户可见变更增加文档放行。每次生产发布都还需要用户对精确 `task_id + manifest hash` 明确批准。

破坏性数据库迁移、新认证流程、新类别 PII 和新外部集成同样要求用户明确批准。这里记录的是本地任务事件和历史事实，不冒充企业 SSO 或外部审批系统的密码学签名。

## v1/v2 项目升级

只有当前 `delivery-manager` 可以发起升级，并取得 `product-manager`、`solution-architect`、`compliance-auditor` 对同一 v2 模板哈希的明确 ACK。14 名现任员工分别确认暂存手册后才原子切换；其中任何确认人在提交前换代，对应岗位都必须由新人重新确认。

升级会保留原 14 个 `role_id`、`employee_id` 和 `routing_epoch`，只新增研发编排师岗位、槽位和新的 `role_id`。新岗位不参与升级前的 14 次确认，提交后才通过全新独立根任务入职。新增目录所有权会回到 `DRAFT`；架构师取得平台和安全岗位对同一 ownership hash 的 ACK 并重新 finalize 前，研发编排师只能对话和发消息，不能写 `capabilities/**` 或 `graphify-out/**`。

如果 v1 已经 FINAL 的自定义所有权把 `capabilities/**` 或 `graphify-out/**` 分配给其他岗位，v2 升级会在任何暂存写入前返回 `ORGANIZATION_OWNERSHIP_CONFLICT`，组织保持 ACTIVE/v1。0.3.0 不会静默转移这些路径；在另行设计并审查所有权迁移前应继续使用 v1。v2 到 v3 不新增岗位，也不改变现有 15 个 `role_id`、`employee_id`、`routing_epoch` 或 FINAL ownership 条目；只通过既有 approval/sync 协议切换模板指针/手册证据和运行时策略。

## 自动模式和降级模式

默认 `auto` 模式由 Hooks 快速落库，再启动短生命周期协调器连接 Codex App Server：创建或唤醒根任务、处理 outbox、归档退休任务，排空后退出，不安装常驻 Windows 服务。

`init(auto)` 后门闸最初是 `UNVERIFIED`。只有 `doctor` 的真实 App Server、认证和权限探测通过并显示 `READY`，才能宣称全自动可用。

如果 App Server、认证、可执行权限或受信任 Hooks 不可用：

- 状态明确显示 `DEGRADED` 或 fallback，而不是假装成功。
- 任务、消息、槽位和轮岗作业继续持久保存为 `PENDING`。
- 用户可为每个缺岗槽位创建全新独立目标任务，再由组织控制任务或当前 `delivery-manager` 签发一次性人工票据。
- 失败或过期票据不能重用；先运行 `reconcile`，再为新目标任务重新签发。

Hooks 必须由用户在 Codex Desktop 中首次审查和信任；插件不能代替用户完成此批准。

## 安装

要求：Windows、Codex Desktop，以及可通过 `python` 调用的 Python 3.11 或更高版本。自动模式还要求本机 Codex App Server 可用并已认证。

在插件源码或解压后的 `agent-workforce` 目录打开 PowerShell：

```powershell
python --version
python scripts\publish_plugin.py
python scripts\publish_plugin.py --verify-only
python scripts\install_personal_marketplace.py
codex plugin add agent-workforce@personal --json
codex plugin list
```

发布器只从当前源码单向发布到 `%USERPROFILE%\plugins\agent-workforce`，使用清单和哈希保护镜像，并拒绝覆盖非托管或已被修改的内容。不要编辑 C 盘镜像，也不要从镜像反向同步源码。

Marketplace 安装器会安全创建或合并 `%USERPROFILE%\.agents\plugins\marketplace.json`，保留其他插件和未知字段；冲突或无效 JSON 会原样拒绝，而不是覆盖。

安装后必须：

1. 完全退出并重新打开 Codex Desktop。
2. 新建一个独立根任务；旧任务不会自动加载新 Skill。
3. 打开 `/hooks`，审查并信任 Agent Workforce Hooks。

## 全新项目：直接给 Codex 的开箱提示词

把下面文字中的路径替换为真实绝对路径：

```text
请完整读取并严格执行 <插件目录>\START_HERE_NEW_DEVICE.txt。
这是一个全新的企业 Web/SaaS 项目，不是旧项目迁移；项目根目录是 <项目绝对路径>。

请使用 $agent-workforce:manage-agent-workforce：
1. 以 auto 模式执行 init，并运行 doctor，报告真实 gate 状态。
2. 查看并 bootstrap enterprise-web-saas-14 version 3，使用稳定 command_id。
3. 按治理 7 岗、研发 4 岗、运营 4 岗创建互相独立的根任务；禁止 fork。
4. 自动能力不可用时保留 PENDING 槽位，指导我按批次逐槽人工入职，不得伪造完成。
5. 最后报告 organization status、15 个 role_id、current employee_id、缺岗数和 ownership 状态。
6. 不要自动安装 Graphify 或任何第三方 Skill；只报告需要我批准的可选项目。
不要回显 session capability、claim token 或其他内部 secret。
```

底层等价流程是：

```text
init
doctor
organization template show enterprise-web-saas-14 --version 3
organization bootstrap enterprise-web-saas-14 --version 3
organization status
```

`bootstrap` 必须在已初始化、尚未绑定员工的全新组织控制根任务中执行，并提供稳定 `command_id`。该控制任务本身不注册为 15 岗中的任何一个员工。只有明确需要旧 14 岗组织时才使用 `--version 1`。

不需要企业模板时，也可使用自由岗位模式；但项目一旦采用组织模板，普通 `role register` 和模板外岗位将被拒绝，扩编只能通过兼容的新模板版本。

## 日常如何让 Agent 使用

在已经初始化的本机项目中，可以直接说：

```text
请使用 $agent-workforce:manage-agent-workforce。
先运行 doctor 和 role status <当前 role_id 或 alias>，读取我当前岗位的未完成任务与待收消息；
开始工作前创建或确认 task_id，实质进展及时保存检查点，结束前更新任务和 ACK 已处理消息。
遇到 STALE_EMPLOYEE 立即停止写入并报告当前在岗员工，不要绕过 fencing。
```

如果要把网站或产品思路交给研发编排师，可以直接说：

```text
请使用 $agent-workforce:orchestrate-workforce-skills，先不要编码。
建立 fixed-snapshot 决策依赖树，每轮只追问一个当前已解锁且影响最大的​​问题，并给出推荐答案和理由；
在我明确确认 shared understanding 前只维护 DRAFT intake，不要路由实现。确认后再生成编排包，
拆成垂直工作流，优先匹配当前 catalog 的 Skill，并为每条工作流建议责任 role_id。
有能力缺口时只报告经过供应链检查的 GitHub 候选，不要安装或执行。
只有 doctor 显示 Graphify READY 时才通过本地适配器使用项目地图。
我的想法：<在这里描述网站、SaaS、功能或改动>
```

CLI 统一入口为：

```powershell
python <plugin-root>\scripts\workforce.py --project-root <project-root> <command>
```

所有命令返回稳定 JSON envelope。成功形如 `{ "ok": true, "code": "...", "data": {}, "nextActions": [] }`；失败包含结构化 `error.code`、说明、是否可重试和详情。调用者应判断字段，不要解析自然语言。

发送者身份来自 Codex 当前根任务的 `CODEX_THREAD_ID` 或 `CODEX_SESSION_ID`，不能通过 CLI 参数伪造。`session_capability`、claim token 和 transfer token 只应通过当前任务的临时环境或 stdin 使用，不能写入任务、消息、交接、日志或仓库文件。

## 换设备

全新设备 + 全新项目：复制发布 ZIP，解压为唯一顶层 `agent-workforce` 目录，让新设备 Codex 完整读取 `START_HERE_NEW_DEVICE.txt`，然后按上面的安装和 bootstrap 流程创建全新的 ID。

延续旧项目：不能只复制插件或 SQLite 文件，也不能让两个设备同时写。它是一次带 fencing 的离线所有权转移：

1. 源设备先给所有未完成任务写当前检查点，结束临时 subagent、轮岗、租约和机器绑定作业。
2. 在全新且未绑定员工的迁移控制任务执行 `device prepare`，直到返回 `copy_ready=true`。
3. 关闭项目相关进程，复制整个项目目录及 `.agent-workforce/`，但不要复制 SQLite `-wal`/`-shm` 边车文件。
4. 目标设备安装导出时完全相同的插件/schema 版本，并为每个岗位创建新的独立根任务执行 `device claim`。
5. 全部角色领取完成、项目重新变为 `ACTIVE` 后，再运行 `doctor` 恢复自动门闸。

源副本会永久成为 `PROJECT_MOVED` 并拒绝继续写入。导出前私自复制出的旧副本无法被远程 fencing，所以设备迁移期间绝不能保留两个可写副本。

兼容规则：schema 8 封存项目必须先用 Agent Workforce 0.1.1 在目标设备完成全部导入并恢复 `ACTIVE`，之后才能安装 0.3.0 升级到 schema 9，再升级到 0.5.16；不得直接用 0.3.0 或 0.5.16 改写旧封存清单。

## 可靠性与安全边界

- v0.5.16 是单机、单 Monorepo、每项目一个 SQLite 库、同一时间一个可写设备。
- “主动”表示被用户输入或 `role_id` 消息唤醒后主动分析，不代表 Codex 关闭时仍在后台思考。
- 共享项目根同一时刻最多一个 active code-writer task；Luna 隔离工作树单独计算。非代码制品工作仍受所有权与 Hook fencing 约束，不据此承诺可并行写入；治理和评审岗位可以只读并行。
- SQLite 使用外键、完整同步、事务、版本/CAS、租约、outbox 和路由纪元 fencing。
- 同一幂等键与同一 payload 返回原结果；同键不同 payload 明确冲突。
- 退休员工的任务更新、发信、ACK 和租约续期都会被拒绝。
- `.agent-workforce` 数据库、生成视图、手册、交接和档案禁止手工编辑。
- 历史档案默认在本机明文长期保留，直到用户明确删除，应按项目敏感等级保护磁盘和备份。
- 本插件不提供多机实时同步、企业 SSO、外部审批系统、管理 UI、生产平台连接器或自动文件冲突解决。
- 它不对任意外部副作用承诺严格 exactly-once，也不能完全解析任意脚本会写哪些文件。

## 验证

源码仓库可运行：

```powershell
python -m unittest discover -s tests -p "test_*.py"
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\manage-agent-workforce
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\orchestrate-workforce-skills
python "$env:USERPROFILE\.codex\skills\.system\skill-creator\scripts\quick_validate.py" skills\execute-sol-luna-work
git diff --check
```

完整 1000 次轮岗压力测试需要显式开启：

```powershell
$env:AGENT_WORKFORCE_FULL_STRESS = "1"
python -m unittest tests.test_full_rotation_stress
```

当前源码常规回归通过；v0.5.16 发布验收还包括 1000 次连续完整轮换、32/64 进程同槽位竞争，以及 SQLite `integrity_check`、`foreign_key_check` 和自定义不变量检查。Skill 文本是策略指导而非密码学 fencing；父 Sol 和 Workforce 数据库检查仍负责身份、路由纪元、工作树证据和交接验收。测试证明的是已覆盖场景中的实现行为，不会消除操作系统、Codex 并发、磁盘故障或外部平台权限带来的实际限制。

父 Sol 先分类任务，只有方案冻结、单一所有权且可安全 Git 隔离的任务才探测 Luna `max`。Luna 或 `max` 不可用时只把可选委派标记 `DEGRADED`，原岗位继续 `SOL_DIRECT`；平台可能已经创建任务但响应不明时，才将该创建动作保持 `PENDING`，先解析唯一任务身份。检查点还要记录 implementation-contract SHA-256、已解析的 `threadId`/`hostId`（或解析前的 `clientThreadId`）、真实 diff、依赖清单与锁文件核验、符号/API 存在性、`git diff --check`、独立 typecheck/build/tests、Sol 复核结论和可回滚收据；员工或 Luna 的文字声明不算验收证据。

## 进一步资料

- [新设备开箱说明](START_HERE_NEW_DEVICE.txt)
- [Skill 使用规则](skills/manage-agent-workforce/SKILL.md)
- [研发编排 Skill](skills/orchestrate-workforce-skills/SKILL.md)
- [CLI 协议](skills/manage-agent-workforce/references/cli-protocol.md)
- [生命周期协议](skills/manage-agent-workforce/references/lifecycle-protocol.md)
- [企业组织协议](skills/manage-agent-workforce/references/organization-protocol.md)
- [架构与不变量](skills/manage-agent-workforce/references/architecture.md)

## 开源许可证

本项目采用 [MIT License](LICENSE) 开源。随包提供的只读 `find-skills` 来源快照与非活动 `grill-me`/`grilling` 参考闭包均保留上游 MIT 声明；Graphify 元数据在 `resources/graphify/` 保留上游 Apache-2.0、随附 MIT 和 NOTICE。便携 ZIP 不再分发 Graphify 运行时本体。
