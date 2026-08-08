# Engineering Orchestrator Tasks

- [x] 1. Template v2 RED tests
  - Acceptance: v1 hash 不变；v2 15 岗、batch 1、append-only 和 ownership 断言先失败。
  - Verify: `python -m unittest tests.test_enterprise_template_contract`
  - Files: `tests/test_enterprise_template_contract.py`

- [x] 2. v2 template and validation
  - Acceptance: 新岗位追加、属于 batch 1、拥有 `capabilities/**` 与 `graphify-out/**`；v1 仍执行原严格顺序。
  - Verify: `python -m unittest tests.test_enterprise_template_contract`
  - Files: `templates/enterprise-web-saas-14/v2.json`, `scripts/agent_workforce/organization.py`

- [x] 3. Real bootstrap and upgrade flow
  - Acceptance: fresh v2 为 7+4+4；v1→v2 保留 14 个现有身份且只新增一个槽位。
  - Verify: `python -m unittest tests.test_organization_upgrade tests.test_organization_coordinator`
  - Files: `tests/test_organization_upgrade.py`, `tests/test_organization_coordinator.py`

- [x] 4. Meta-Skill RED contract
  - Acceptance: 两个活动 Skill、四态、provider/result 状态、安全边界、Graphify 生命周期、role_id 消息和 namespaced prompt 断言先失败。
  - Verify: `python -m unittest tests.test_skill_orchestrator`
  - Files: `tests/test_skill_orchestrator.py`

- [x] 5. Pin and verify upstream find-skills
  - Acceptance: 精确上游文本、provenance 和 MIT notice 随包保存；commit/blob/两个 SHA-256 可复验，原版不作为活动 Skill。
  - Verify: `python -m unittest tests.test_skill_orchestrator tests.test_publish tests.test_portable_build`
  - Files: `skills/orchestrate-workforce-skills/references/*`, `tests/test_skill_orchestrator.py`

- [x] 6. Create reusable Skill and safe adapter
  - Acceptance: `init_skill.py` 生成的 Skill 能拆解思路、最小选择、调用受控 find-skills 发现、GitHub 只读评估、按成熟度使用 Graphify 并路由建议；不运行 npx。
  - Verify: `quick_validate.py skills/orchestrate-workforce-skills` and Task 4 test
  - Files: `skills/orchestrate-workforce-skills/SKILL.md`, `skills/orchestrate-workforce-skills/agents/openai.yaml`

- [x] 7. Enforce install fence and fail-closed packaging
  - Acceptance: 研发编排师执行 Skill 安装/更新/删除被 Hook 拒绝；publisher 与 ZIP 缺少第二 Skill、快照/notice 或哈希漂移时拒绝。
  - Verify: `python -m unittest tests.test_organization_hooks tests.test_publish tests.test_portable_build`
  - Files: `scripts/agent_workforce/hooks.py`, `scripts/publish_plugin.py`, `scripts/build_portable.py`, corresponding tests

- [x] 8. Protocol documentation
  - Acceptance: manage Skill 和四份协议准确说明 v1/v2、15 岗和能力推荐边界。
  - Verify: `python -m unittest tests.test_bootstrap_kit tests.test_skill_orchestrator`
  - Files: `skills/manage-agent-workforce/SKILL.md`, `skills/manage-agent-workforce/references/*.md`

- [x] 9. User-facing docs and version
  - Acceptance: 0.3.0 元数据、中英文用法、新设备 v2 入职及升级说明一致。
  - Verify: plugin validator and bootstrap-kit tests
  - Files: `.codex-plugin/plugin.json`, `README.md`, `README.zh-CN.md`, `START_HERE_NEW_DEVICE.txt`, `portable/NEW_PROJECT_AGENTS.md`

- [x] 10. Forward and full verification
  - Acceptance: 六类 fresh-context 用例（含 skills.sh 故障与 Graphify 生命周期）通过；完整回归、两个 Skill 校验、插件、ZIP 和镜像验证通过。
  - Verify: commands in `tasks/capability-orchestrator-spec.md`
  - Files: no new production files unless an evaluation reveals a verified gap
