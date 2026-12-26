# command_platform

本仓库是指控调度平台的公开单仓，用于统一保存设计、Phase 0 技术验证、Phase 1–8 实施方案、后续源码、契约与测试。目前已完成文档冻结和 Phase 0 技术验证，Phase 1 工程实施尚未启动。

## 文档入口

- [文档总索引](docs/README.md)
- [公开单仓与 VS Code 本地开发指南](docs/development/1.0.repository-setup.md)
- [Phase 1 工程基础与通信 SDK 实施方案](docs/development/1.phase1-implementation.md)
- [Phase 0 技术验证报告](docs/records/phase0/0.phase0-validation.md)
- [第一阶段 Phase 0–8 联合审查](docs/records/stage1/1.10.stage1-joint-review.md)
- [工程协作规则](AGENTS.md)

设计与验收以 `docs/` 为准。根目录只保留项目入口、协作规则以及经明确授权的预检或工程配置文件。

## 当前状态

- Phase 0：Z1–Z3 通过；Z4 原共用查询入口未通过，摘要与详情双入口方案已冻结，正式服务复验待实施。
- Phase 1–8：设计与实施方案已冻结，全部工程验收用例均为 `NOT_STARTED`。
- 仓库预检：`docs/` 基线已建立；预检完成后按 Phase 1 的 PR01–PR11 逐步实施。
