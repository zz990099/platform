# Stage 2 · 设计、实施方案与过程记录

[文档总索引](../README.md) · [Stage 1 基线](../stage1/README.md)

**设计已冻结；Stage 2 Phase 0、Phase 1、Phase 2 PASS；Phase 3 的 P2-3-01、P2-3-02 已合并且 A2-3-01–06 PASS，P2-3-03 候选实现与 A2-3-07–09 验证 PASS、待 PR 合并，A2-3-10–20 与 Phase 4–8 尚未开工。** Phase 0–8 全部设计、实施方案及联合自审已形成，产品代码按路线门禁和实施方案顺序推进；文档合入、候选自测或单个 PR 合并均不等于产品验收。

Phase 4A 切换 Web 业务协议，4B 装配场景与交互，Phase 5 交付 Web Runtime 和工作台扩展。历史评审记录保留当时结论。

[Phase 0–3 复审修复方案与验收对照](records/reviews/05.phase0-3-corrective-plan.md) · R1–R6 已纳入当前设计和实施方案，保留历史审查结论。前四期共 24 个计划 PR、59 组验收。

[Phase 4/5 联合设计冻结](records/reviews/08.phase4-5-joint-design-freeze.md) · [实施方案联合审查](records/reviews/09.phase4-5-joint-implementation-review.md) · 两期新增 12 个计划 PR、38 组验收。Phase 0–5 共 36 个计划 PR、97 组验收；Phase 0–2 已放行，Phase 3 已完成 P2-3-01、P2-3-02 与 A2-3-01–06，P2-3-03 候选通过 A2-3-07–09，Stage 2 产品验收尚未完成。

[Phase 1–2 联合设计审查与冻结记录](records/reviews/01.phase1-2-joint-design-review.md) · [Phase 1–2 实施方案联合审查](records/reviews/02.phase1-2-joint-implementation-review.md) · [Phase 3 决策及设计复审](records/reviews/03.phase3-design-review.md) · [Stage 2 全量联合复审及 Phase 3 原型](records/reviews/04.phase0-3-joint-implementation-review.md)，产品验收另行开展。

[文档迁移与修订自审](records/reviews/17.stage2-document-import-review.md) · [总体设计](design/00.overview.md) · [延期范围](design/02.deferred.md) · [实施路线](00.roadmap.md)

| 阶段 | 设计 | 实施方案 | 实际记录 |
|---|---|---|---|
| Phase 0 仓库重构 | [设计](design/01.phase0-repository-structure.md) | [实施](implementation/00.phase0-repository-restructure.md) | [PASS](records/phase0/00.phase0-record.md) |
| Phase 1 BT Action Server 基础 | [已冻结](design/03.bt-action-server.md) | [实施](implementation/01.phase1-bt-action-server.md) | [PASS](records/phase1/01.phase1-record.md) |
| Phase 2 行为树引擎与 XML DSL | [已冻结](design/04.behavior-tree.md) | [实施](implementation/02.phase2-behavior-tree.md) | [PASS](records/phase2/02.phase2-record.md) |
| Phase 3 契约绑定与标准节点 | [已确认设计](design/05.contract-binding-and-nodes.md) | [实施](implementation/03.phase3-contract-binding-and-nodes.md) | [P2-3-01、P2-3-02 已合并且 A2-3-01–06 PASS；P2-3-03 候选验证 PASS、待 PR 合并；其余 NOT_STARTED](records/phase3/03.phase3-record.md) |
| Phase 4 单场景 Web Gateway 与人工交互 | [4A 业务协议](design/07.web-protobuf.md) · [已冻结，v0.5 勘误](design/06.web-gateway-and-interaction.md) · [v0.2 历史复审](records/reviews/06.phase4-design-review.md) | [实施](implementation/04.phase4-web-gateway-and-interaction.md) | NOT_STARTED |
| Phase 5 Web Runtime 与工作台扩展 | [已冻结，v1.1 勘误](design/08.web-runtime-and-devkit.md) · [4/5 联合复审](records/reviews/07.phase4-5-joint-design-review.md) | [实施](implementation/05.phase5-web-runtime-and-devkit.md) | NOT_STARTED |
| Phase 6 地理空间与空中巡逻 | [6A 地理与高度](design/09.geospatial-and-height-reference.md) · [6B 设备与分区](design/10.aircraft-and-area-allocation.md) · [6C 编排与复查](design/11.aerial-patrol-orchestration.md) · [联合验证与冻结](records/reviews/10.phase6-joint-design-review.md) | [实施](implementation/06.phase6-geospatial-and-aerial-patrol.md) · [自审](records/reviews/11.phase6-implementation-review.md) | NOT_STARTED |
| Phase 7 离线地理地图与空中巡逻工作台 | [设计](design/12.phase7-aerial-workbench.md) · [联合验证](records/reviews/12.phase7-joint-design-review.md) · [冻结](records/reviews/13.phase7-design-freeze.md) | [实施](implementation/07.phase7-offline-map-and-workbench.md) · [自审](records/reviews/14.phase7-implementation-review.md) | NOT_STARTED |
| Phase 8 可靠性与工程交付 | [已冻结 v0.4](design/13.phase8-reliability-and-delivery.md) · [联合复审](records/reviews/15.phase8-joint-design-review-v0.1.md) · [详细设计自审](records/reviews/16.phase8-detailed-design-review-v0.1.md) · [整体冻结](records/reviews/20.stage2-design-freeze.md) | [实施](implementation/08.phase8-reliability-and-delivery.md) · [全期联合复审](records/reviews/21.phase8-implementation-joint-review.md) | NOT_STARTED |

Phase 0–7 共 53 个计划 PR、165 组正式验收；Phase 8 共 9 个计划 PR、44 组正式验收；合计 **62 个计划 PR、209 组正式验收**。全部设计已冻结，方案已联合自审，前序决策和编号不改。设计专题使用两位顺序号（00–13），实施方案编号等于实际 Phase 号（00–08），设计过程记录在 reviews 中按顺序独立编号。正式 PR、验收及决策编号不因文件迁移而改变。开工后在本页登记对应阶段执行记录，不创建空文件。先满足 [路线图门禁](00.roadmap.md)，再按期实施。

[文档目录重构与复审](records/reviews/18.documentation-layout-review.md) · [Phase 0–8 联合审查、修订与冻结前复审](records/reviews/19.stage2-phase0-8-joint-review.md)
