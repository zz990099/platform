# Stage 1 · 现有实现与历史记录

[文档总索引](../README.md) · [Stage 2 目录](../stage2/README.md)

首次建仓请读[公开单仓、VS Code 与 Codex 开发指南](../development/00.repository-setup.md)。工程实现及专项验证约束按主题查阅[工程参考](../development/01.engineering-reference.md)。Stage 1 Phase 1–8 已实施；Phase 1–7 工程验收完成，Phase 8 本机 Mock 阶段验收通过，原完整外场扩展项未执行；各阶段当前状态以对应实施记录为准。代码、设计和测试计划归同一公开仓库，身份文件、站点配置实值、原始日志及实验归档留在仓库外。

先读[总体设计](design/00.overview.md)，再按下表定位工作。当前验证结论以 [Phase 0 实测报告](records/phase0/00.phase0-validation.md) 为准。Z1 单次长等待、Z2 有界入口、Z3 标准生成均已有技术证据；Z4 原方案未通过，双入口对照 33/33 符合预期，并已在 P3-04/A7-09 和 P8 本机交付验收中复验。当前阶段只要求本机单容器部署、本机浏览器访问和三台 Mock 设备；原完整外场扩展项 A8-01、真实异机 A8-03/A8-06、A8-08 未执行。

| 范围 | 设计 | 实施方案 | 实际记录 |
|---|---|---|---|
| 全局 | [总体](design/00.overview.md) · [延期清单](design/02.deferred.md) · [联合审查](records/reviews/01.joint-review.md) | 见各 Phase | 联合审查保留冻结前的评审意见，后续状态看本页、[文档一致性收尾记录](records/reviews/02.document-closure.md)和各阶段记录 |
| Phase 0 技术验证 | [Z1–Z4 定义在 §1.1](implementation/01.phase1-engineering-and-communication-sdk.md) | 无独立产品实现 | [验证报告](records/phase0/00.phase0-validation.md)，证据包独立留存 |
| Phase 1 工程基础与 SDK | [设计](design/01.phase1-communication-sdk.md) | [实施](implementation/01.phase1-engineering-and-communication-sdk.md) | [PR01–PR11 实施与交付记录](records/phase1/01.phase1-record.md) |
| Phase 2 设备接入 | [设备联合设计](design/03.device-manager.md) | [实施](implementation/02.phase2-device-management.md) | [P2-01–P2-06 实施记录](records/phase2/02.phase2-record.md) |
| Phase 3 资源管理 | [设计](design/04.resource-manager.md) | [实施](implementation/03.phase3-resource-management.md) | [P3-01–P3-04 实施记录](records/phase3/03.phase3-record.md) |
| Phase 4 设备执行 | [设备联合设计](design/03.device-manager.md) | [实施](implementation/04.phase4-device-action-execution.md) | [P4-01–P4-04 实施记录](records/phase4/04.phase4-record.md) |
| Phase 5 任务控制 | [设计](design/05.task-control.md) | [实施](implementation/05.phase5-task-control.md) | [P5-01–P5-06 实施记录](records/phase5/05.phase5-record.md) |
| Phase 6 空间与 Web | [空间](design/06.spatial-model.md) · [Web](design/07.web-platform.md) | [实施](implementation/06.phase6-spatial-and-web-platform.md) | [P6-01–P6-09 实施记录](records/phase6/06.phase6-record.md) |
| Phase 7 运行期可靠性 | [设计](design/08.runtime-reliability.md) | [实施](implementation/07.phase7-runtime-reliability.md) | [P7-01–P7-06 实施记录](records/phase7/07.phase7-record.md) |
| Phase 8 模拟集成与交付 | [设计和冻结记录](design/09.mock-delivery.md) | [实施](implementation/08.phase8-mock-delivery.md) | [P8-01–P8-06 实施记录](records/phase8/08.phase8-record.md) |
