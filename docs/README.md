# 指控调度平台文档

**v1.22 · 2027-01-02 · Stage 1 本机 Mock 验收完成 · Stage 2 Phase 0、Phase 1 PASS；Phase 2 P2-2-01–05 与 Issue #84 修复已合并，P2-2-06 候选验证 PASS、待 PR 合并 · Phase 3–8 尚未开工**

## 1. 按 Stage 阅读

| 范围 | 文档入口 | 当前状态 |
|---|---|---|
| Stage 1 | [阶段索引](stage1/README.md) · [总体设计](stage1/design/00.overview.md) | 当前已实现基线及历史验收，本机 Mock 通过；外场扩展未执行 |
| Stage 2 | [阶段索引](stage2/README.md) · [总体设计](stage2/design/00.overview.md) · [路线与阶段门禁](stage2/00.roadmap.md) | Phase 0、Phase 1 PASS；Phase 2 P2-2-01–05 与 Issue #84 修复已合并，P2-2-06 候选验证 PASS、待 PR 合并 |
| Stage 3 | [增强清单](stage3/00.enhancements.md) | 尚未实施，不属于 Stage 2 验收 |

当前代码与未来设计必须分开。Stage 1 设计和已交付记录描述既有基线；Stage 2 已获授权并在实际实施，已完成切片按正式记录逐项替换对应约束，尚未实施的设计继续作为目标规范。现行设计定义职责、接口与语义；实施方案定义切片和验收；过程记录保存证据与历史结论，不覆盖现行设计。发生冲突先定位 Stage、Phase 与版本，按协作规则记录并评审。

## 2. 跨阶段开发指南

| 编号 | 文件 | 适用范围 |
|---|---|---|
| 00 | [repository-setup](development/00.repository-setup.md) | 公开单仓、VS Code/Codex、本地环境与首次建仓历史步骤 |
| 01 | [engineering-reference](development/01.engineering-reference.md) | 工程操作与专项验证参考，当前为 Stage 1 基线；按正式切片更新 |

[协作规则](../AGENTS.md) · [当前开发与验证入口](../CONTRIBUTING.md)

## 3. 目录与编号规则

```text
docs/
├── README.md
├── development/             # 00、01… 跨阶段开发指南
├── stage1/
│   ├── README.md
│   ├── design/              # 00–09 专题
│   ├── implementation/      # 01–08 对应 Phase（Phase 0 是原验证）
│   └── records/
│       ├── reviews/         # 跨阶段审查与历史决策
│       └── phaseN/          # 本期实施、验证、差异与证据
├── stage2/
│   ├── README.md
│   ├── 00.roadmap.md
│   ├── design/              # 00–13 专题
│   ├── implementation/      # 00–08 对应 Phase
│   └── records/
│       ├── reviews/         # 01–21
│       └── phaseN/          # 已实施阶段记录
└── stage3/
    └── 00.enhancements.md
```

- 阶段由目录标识，不再以文件名首段重复表示 Stage。共享开发文档使用 `NN.<topic>.md`（两位数字，按主题顺序）；阶段设计同样使用两位专题号，00 为总体设计。专题号不等同 Phase 号。
- 阶段实施方案使用 `NN.phaseN-<topic>.md`，NN 是两位 Phase 号，例如 `00.phase0-repository-restructure.md`。Phase 0 没有单独实施方案时不建占位文件。
- 跨期记录使用 `records/reviews/NN.<topic>.md`，独立顺序编号；正在实施的阶段使用 `records/phaseN/NN.phaseN-record.md`。Stage 1 Phase 0 的验证报告是已存在的特例。正式 PR、验收、问题、决策及历史记录中的原始编号不随目录移动而改变。历史文件原路径与审查依据在[目录重构记录](stage2/records/reviews/18.documentation-layout-review.md)中可追溯。
- 每个 Stage 的 README 直接索引其全部 Markdown；根索引链接阶段 README 与全部共享文档。新增文件须在所属索引登记，禁止旧目录兼容副本、空实施记录和同义重复文档。

## 4. 后续过程记录

设计与实施方案在对应 Stage 目录维护。设计复审、原型验证、冻结与跨期修订放在 reviews；已开工阶段按切片维护阶段实施记录，并在所属 Stage README 登记。证据与原始日志保留在 CI 或受控外部归档，不提交凭据、现场数据、私有提示词或未脱敏日志。

| 日期与提交 | PR / 用例 | 预期与实测差异 | 结果 | 证据位置 | 处置与复验 |
|---|---|---|---|---|---|
| 实际日期、commit 或候选 ID | 既有切片、用例及变体 | 最短复现条件与实际现象 | NOT_STARTED / BLOCKED / FAIL / PASS | CI 运行、附件、日志摘要 | 负责人、关联变更、复验范围 |

过程记录发现设计问题时先记录原文、触发证据、影响及最小修订，确认后同步设计、实施方案及验收；保留原始失败与复验。评审意见、技术原型与产品运行结果分开；未执行、条件不足和失败不得写作通过。正式证据关联固定提交、配置、版本及可验证摘要。
