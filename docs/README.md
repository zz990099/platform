# 指控调度平台文档

**v1.2 · 2026-12-30 · Phase 1–8 已实施 · 当前阶段本机 Mock 验收完成 · 原完整外场扩展项未执行**

首次建仓请读[公开单仓、VS Code 与 Codex 开发指南](development/1.0.repository-setup.md)。工程实现及专项验证约束按主题查阅[工程参考](development/1.0.engineering-reference.md)。Phase 1–8 已实施；Phase 1–7 工程验收完成，Phase 8 当前本机 Mock 阶段验收通过，原完整外场扩展项未执行；各阶段当前状态以对应实施记录为准。代码、设计和测试计划归同一公开仓库，身份文件、站点配置实值、原始日志及实验归档留在仓库外。

先读[总体设计](design/1.command-platform.md)，再按下表定位工作。当前验证结论以 [Phase 0 实测报告](records/phase0/0.phase0-validation.md) 为准。Z1 单次长等待、Z2 有界入口、Z3 标准生成均已有技术证据；Z4 原方案未通过，双入口对照 33/33 符合预期，并已在 P3-04/A7-09 和 P8 本机交付验收中复验。当前阶段只要求本机单容器部署、本机浏览器访问和三台 Mock 设备；原完整外场扩展项 A8-01、真实异机 A8-03/A8-06、A8-08 未执行。

## 1. 目录索引

| 范围 | 设计 | 实施方案 | 实际记录 |
|---|---|---|---|
| 全局 | [总体](design/1.command-platform.md) · [延期清单](design/1.2.deferred.md) · [联合审查](records/stage1/1.10.stage1-joint-review.md) | 见各 Phase | 联合审查保留冻结前的评审意见，后续状态看本页、[文档一致性收尾记录](records/stage1/1.11.stage1-document-closure.md)和各阶段记录 |
| Phase 0 技术验证 | [Z1–Z4 定义在 §1.1](development/1.phase1-implementation.md) | 无独立产品实现 | [验证报告](records/phase0/0.phase0-validation.md)，证据包独立留存 |
| Phase 1 工程基础与 SDK | [设计](design/1.1.phase1-design.md) | [实施](development/1.phase1-implementation.md) | [PR01–PR11 实施与交付记录](records/phase1/1.phase1-record.md) |
| Phase 2 设备接入 | [设备联合设计](design/1.3.device-manager.md) | [实施](development/2.phase2-implementation.md) | [P2-01–P2-06 实施记录](records/phase2/2.phase2-record.md) |
| Phase 3 资源管理 | [设计](design/1.4.resource-manager.md) | [实施](development/3.phase3-implementation.md) | [P3-01–P3-04 实施记录](records/phase3/3.phase3-record.md) |
| Phase 4 设备执行 | [设备联合设计](design/1.3.device-manager.md) | [实施](development/4.phase4-implementation.md) | [P4-01–P4-04 实施记录](records/phase4/4.phase4-record.md) |
| Phase 5 任务控制 | [设计](design/1.5.task-control.md) | [实施](development/5.phase5-implementation.md) | [P5-01–P5-06 实施记录](records/phase5/5.phase5-record.md) |
| Phase 6 空间与 Web | [空间](design/1.6.spatial-model.md) · [Web](design/1.7.web-platform.md) | [实施](development/6.phase6-implementation.md) | [P6-01–P6-09 实施记录](records/phase6/6.phase6-record.md) |
| Phase 7 运行期可靠性 | [设计](design/1.8.runtime-reliability.md) | [实施](development/7.phase7-implementation.md) | [P7-01–P7-06 实施记录](records/phase7/7.phase7-record.md) |
| Phase 8 模拟集成与交付 | [设计和冻结记录](design/1.9.mock-delivery.md) | [实施](development/8.phase8-implementation.md) | [P8-01–P8-06 实施记录](records/phase8/8.phase8-record.md) |

## 2. 后续过程文档怎么放

| 位置 | 放什么 | 何时更新 |
|---|---|---|
| `docs/design/` | 当前有效的职责、公开接口、例外语义、验收约定与延期范围 | 设计变更经确认时更新。历史联合审查保留当时判断 |
| `docs/development/` | 怎么实现、PR 切片、先后依赖、预期测试及验收编号 | 实施方法或依赖变化时更新，与实际结果分开 |
| `docs/records/phaseN/`、`docs/records/stage1/` | 实施期间的进展、偏差、决策依据、失败和复验、阶段验收结论 | 启动该 Phase 后按需创建。保留证据与提交之间的关系 |
| PR、Issue、CI 制品 | 单次代码讨论、缺陷跟踪、完整测试输出、覆盖率、长测和浏览器记录 | 原处留存。正式验收记录引用固定提交及可长期访问的制品地址或摘要 |

**每个实施阶段先用一份记录。** 例如将来启动 Phase 1 时，创建 `docs/records/phase1/1.phase1-record.md`。按现有 PR01–PR11 增量更新，不要求每个 PR 单独写报告。收尾时在同一份文档给出验收结论。只有可独立复用的实验、重大偏差或多轮候选报告需要另附文件。未启动的阶段无需创建空目录。

建议保留下表所列字段。按“来源文档 + 用例编号”引用已有验收，不再发明第二套编号。

| 日期与提交 | PR / 用例 | 预期与实测差异 | 结果 | 证据位置 | 处置与复验 |
|---|---|---|---|---|---|
| 实际日期、commit 或候选 ID | 既有切片、用例与变体 | 最短复现条件、实际现象 | NOT_STARTED / BLOCKED / FAIL / PASS | CI 运行、附件、日志摘要 | 负责人、关联变更、复验范围 |

处理规则如下。

- 过程记录发现设计问题时，先写明重现条件、影响和建议。确认后才改动设计及依赖它的实施方案，并在记录中反向链接。保留首次失败和后续成功两条证据。
- 评审意见与运行结果分开。测试未运行、条件不满足、实测失败分别记录，禁止直接改写为通过。单个成功样例不能代表整组用例。
- 日常日志放在工作目录或 CI。只随文档归档小型、脱敏且对结论必要的证据。Phase 0 离线证据包单独保管，公开报告保留校验值。跨 Phase 联合审查归入 stage1，标明历史状态。正式长期归档保留校验值、配置差异与版本，排除私钥、令牌和未脱敏日志。
- 设计编号中的 `1.x` 表示第一阶段的专题顺序。实施和过程目录使用工程 Phase 号。1.0 是 Phase 1 的建仓前导指南，无额外 PR 编号。Phase 0 的验证入口沿用现有 §1.1，不另写一份实施方案。
