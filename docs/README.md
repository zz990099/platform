# 指控调度平台文档

**v1.17 · 2026-12-31 · Stage 1 本机 Mock 验收完成 · Stage 2 Phase 0–7 设计与实施方案已形成，Phase 8 v0.3 未冻结 · Stage 2 产品实施 NOT_STARTED**

## 0. 阅读入口与规范优先级

| 使用场景 | 从哪里开始 | 状态 |
|---|---|---|
| 使用、维护当前已实现平台 | [Stage 1 总体设计](design/1.command-platform.md)、[Stage 1 文档索引](#1-stage-1-现有实现与历史记录) | 本机 Mock 验收完成；外场扩展未执行 |
| 规划 Stage 2 或准备实施 | [Stage 2 总体设计](design/2.command-platform.md)、[实施路线与阶段门禁](development/2.stage2-roadmap.md)、[Stage 2 文档索引](#2-stage-2-设计实施方案与决策记录) | Phase 0–7 已有实施方案；Phase 8 未冻结、实施方案待编制 |
| 查后续增强 | [Stage 3 增强清单](design/3.1.enhancements.md) | 未实施，不属于 Stage 2 验收 |

**当前代码与未来设计必须分开。** Stage 1 设计和已交付记录描述现有基线；Stage 2 是目标规范，获用户明确启动授权且满足路线图门禁后，按切片替换对应 Stage 1 约束，未替换的约束继续有效。已经确认的设计定义职责、接口和语义；实施方案定义切片、依赖及验收；过程记录追溯决策、验证范围与历史差异，不覆盖现行设计。发现冲突时先定位版本和阶段，按协作规则记录并评审，不能直接凭历史记录修改冻结规范。

**文档路径约定。** 保留已经由检查器、测试、示例和已有实施方案引用的物理路径，不复制或搬迁 Stage 1 文档。按阶段、文档角色和编号识别：
- `design/1.*` 是 Stage 1 专题，`design/2.*` 是 Stage 2 专题，`design/3.*` 是 Stage 3 专题。
- `development/1.0.*` 为现行开发指南与工程参考；`development/N.phaseN-implementation.md` 为 Stage 1；`development/2.N.phaseN-implementation.md` 为 Stage 2，`development/2.stage2-roadmap.md` 为其路线。
- `records/phaseN/` 和 `records/stage1/` 属 Stage 1；`records/stage2/` 保存 Stage 2 跨期设计过程，`records/stage2/phaseN/` 保存开工后的阶段实施记录。

[协作规则](../AGENTS.md) · [当前开发与验证入口](../CONTRIBUTING.md)

## 1. Stage 1 现有实现与历史记录

首次建仓请读[公开单仓、VS Code 与 Codex 开发指南](development/1.0.repository-setup.md)。工程实现及专项验证约束按主题查阅[工程参考](development/1.0.engineering-reference.md)。Stage 1 Phase 1–8 已实施；Phase 1–7 工程验收完成，Phase 8 本机 Mock 阶段验收通过，原完整外场扩展项未执行；各阶段当前状态以对应实施记录为准。代码、设计和测试计划归同一公开仓库，身份文件、站点配置实值、原始日志及实验归档留在仓库外。

先读[总体设计](design/1.command-platform.md)，再按下表定位工作。当前验证结论以 [Phase 0 实测报告](records/phase0/0.phase0-validation.md) 为准。Z1 单次长等待、Z2 有界入口、Z3 标准生成均已有技术证据；Z4 原方案未通过，双入口对照 33/33 符合预期，并已在 P3-04/A7-09 和 P8 本机交付验收中复验。当前阶段只要求本机单容器部署、本机浏览器访问和三台 Mock 设备；原完整外场扩展项 A8-01、真实异机 A8-03/A8-06、A8-08 未执行。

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

## 2. Stage 2 设计、实施方案与决策记录

**产品实施门禁尚未开放。** 文档基线的合入不是产品实施授权。Phase 0–8 全部设计、实施方案及联合审查经确认后方可开始产品代码（含 Phase 0）。

Phase 4A 切换 Web 业务协议，4B 装配场景与交互，Phase 5 交付 Web Runtime 和工作台扩展。历史评审记录保留当时结论。

[Phase 0–3 复审修复方案与验收对照](records/stage2/2.4.phase0-3-corrective-plan.md) · R1–R6 已纳入当前设计和实施方案，保留历史审查结论。前四期共 24 个计划 PR、59 组验收。

[Phase 4/5 联合设计冻结](records/stage2/2.4-5.joint-design-freeze.md) · [实施方案联合审查](records/stage2/2.4-5.joint-implementation-review.md) · 两期新增 12 个计划 PR、38 组验收。Phase 0–5 共 36 个计划 PR、97 组验收，产品实施与验收均未启动。

[Phase 1–2 联合设计审查与冻结记录](records/stage2/2.1-2.joint-design-review.md) · [Phase 1–2 实施方案联合审查](records/stage2/2.1-2.joint-implementation-review.md) · [Phase 3 决策及设计复审](records/stage2/2.3.phase3-design-review.md) · [Stage 2 全量联合复审及 Phase 3 原型](records/stage2/2.3.joint-implementation-review.md)，产品验收另行开展。

[文档迁移与修订自审](records/stage2/2.14.stage2-document-import-review.md) · [总体设计](design/2.command-platform.md) · [延期范围](design/2.2.deferred.md) · [实施路线](development/2.stage2-roadmap.md)

| 阶段 | 设计 | 实施方案 | 实际记录 |
|---|---|---|---|
| Phase 0 仓库重构 | [设计](design/2.1.phase0-design.md) | [实施](development/2.0.phase0-implementation.md) | NOT_STARTED |
| Phase 1 BT Action Server 基础 | [已冻结](design/2.3.bt-action-server.md) | [实施](development/2.1.phase1-implementation.md) | NOT_STARTED |
| Phase 2 行为树引擎与 XML DSL | [已冻结](design/2.4.behavior-tree.md) | [实施](development/2.2.phase2-implementation.md) | NOT_STARTED |
| Phase 3 契约绑定与标准节点 | [已确认设计](design/2.5.contract-binding-and-nodes.md) | [实施](development/2.3.phase3-implementation.md) | NOT_STARTED |
| Phase 4 单场景 Web Gateway 与人工交互 | [4A 业务协议](design/2.7.web-protobuf.md) · [已冻结 v0.4](design/2.6.web-gateway-and-interaction.md) · [v0.2 历史复审](records/stage2/2.5.phase4-design-review.md) | [实施](development/2.4.phase4-implementation.md) | NOT_STARTED |
| Phase 5 Web Runtime 与工作台扩展 | [已冻结 v1.0](design/2.8.web-runtime-and-devkit.md) · [4/5 联合复审](records/stage2/2.6.phase4-5-joint-design-review.md) | [实施](development/2.5.phase5-implementation.md) | NOT_STARTED |
| Phase 6 地理空间与空中巡逻 | [6A 地理与高度](design/2.9.geospatial-and-height-reference.md) · [6B 设备与分区](design/2.10.aircraft-and-area-allocation.md) · [6C 编排与复查](design/2.11.aerial-patrol-orchestration.md) · [联合验证与冻结](records/stage2/2.7.phase6-joint-design-review.md) | [实施](development/2.6.phase6-implementation.md) · [自审](records/stage2/2.8.phase6-implementation-review.md) | NOT_STARTED |
| Phase 7 离线地理地图与空中巡逻工作台 | [设计](design/2.12.phase7-aerial-workbench.md) · [联合验证](records/stage2/2.9.phase7-joint-design-review.md) · [冻结](records/stage2/2.10.phase7-design-freeze.md) | [实施](development/2.7.phase7-implementation.md) · [自审](records/stage2/2.11.phase7-implementation-review.md) | NOT_STARTED |
| Phase 8 可靠性与工程交付 | [详细设计 v0.3](design/2.13.phase8-reliability-and-delivery-v0.3.md) · [联合复审](records/stage2/2.12.phase8-joint-design-review-v0.1.md) · [自审](records/stage2/2.13.phase8-detailed-design-review-v0.1.md) | 待编制 | NOT_STARTED |

Phase 0–7 共 53 个计划 PR、165 组正式验收，Phase 8 详细设计 v0.3 已自审，未冻结。Stage 2 独立编号，Stage 1 原编号和记录保持不变。新增专题按 `design/2.x.<topic>.md` 编号（2.1 重构、2.2 延期清单、2.3 BT Action Server、2.4 行为树与 XML、2.5 契约绑定与标准节点、2.6 单场景 Web Gateway 与人工交互、2.7 Web 二进制业务协议、2.8 Web Runtime 与 DevKit、2.9–2.11 空中巡逻、2.12 离线地图与工作台、2.13 可靠性与交付）。实施按 `development/2.N.phaseN-implementation.md`。记录按 `records/stage2/phaseN/N.phaseN-record.md`。只链接已存在文件，启动后再登记实际记录。先完成 Stage 2 全部 Phase 的设计及实施方案并经确认，再启动产品代码；各期验收按路线图依次放行。

## 3. Stage 3 增强清单

[增强清单](design/3.1.enhancements.md) · S3-BT-01 错误码与 XML 条件重试，S3-AIR-01 设备检测能力健康状态。均未实施。

## 4. 后续过程文档怎么放

| 位置 | 放什么 | 何时更新 |
|---|---|---|
| `docs/design/` | 当前有效的职责、公开接口、例外语义、验收约定与延期范围 | 设计变更经确认时更新。历史联合审查保留当时判断 |
| `docs/development/` | 怎么实现、PR 切片、先后依赖、预期测试及验收编号 | 实施方法或依赖变化时更新，与实际结果分开 |
| `docs/records/stage2/` | Stage 2 设计决策、联合审查、原型验证及冻结记录 | 设计期间按需创建，保留历史版本与验证边界 |
| `docs/records/phaseN/`、`docs/records/stage1/`、`docs/records/stage2/phaseN/` | 实施期间的进展、偏差、决策依据、失败和复验、阶段验收结论 | 启动该 Phase 后按需创建。保留证据与提交之间的关系 |
| PR、Issue、CI 制品 | 单次代码讨论、缺陷跟踪、完整测试输出、覆盖率、长测和浏览器记录 | 原处留存。正式验收记录引用固定提交及可长期访问的制品地址或摘要 |

**每个实施阶段先用一份记录。** 例如启动 Stage 2 Phase 1 时，创建 `docs/records/stage2/phase1/1.phase1-record.md`。按实施方案的 PR 切片增量更新，不要求每个 PR 单独写报告。收尾时在同一份文档给出验收结论。只有可独立复用的实验、重大偏差或多轮候选报告需要另附文件。未启动的阶段无需创建空目录。

建议保留下表所列字段。按“来源文档 + 用例编号”引用已有验收，不再发明第二套编号。

| 日期与提交 | PR / 用例 | 预期与实测差异 | 结果 | 证据位置 | 处置与复验 |
|---|---|---|---|---|---|
| 实际日期、commit 或候选 ID | 既有切片、用例与变体 | 最短复现条件、实际现象 | NOT_STARTED / BLOCKED / FAIL / PASS | CI 运行、附件、日志摘要 | 负责人、关联变更、复验范围 |

处理规则如下。

- 过程记录发现设计问题时，先写明重现条件、影响和建议。确认后才改动设计及依赖它的实施方案，并在记录中反向链接。保留首次失败和后续成功两条证据。
- 评审意见与运行结果分开。测试未运行、条件不满足、实测失败分别记录，禁止直接改写为通过。单个成功样例不能代表整组用例。
- 日常日志放在工作目录或 CI。只随文档归档小型、脱敏且对结论必要的证据。Phase 0 离线证据包单独保管，公开报告保留校验值。跨 Phase 联合审查归入对应 Stage 目录，标明历史状态。正式长期归档保留校验值、配置差异与版本，排除私钥、令牌和未脱敏日志。
- 设计编号中的 `1.x` 表示第一阶段的专题顺序。实施和过程目录使用工程 Phase 号。1.0 是 Phase 1 的建仓前导指南，无额外 PR 编号。Stage 1 Phase 0 的验证入口沿用现有 §1.1，不另写一份实施方案。
