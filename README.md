# command_platform

本仓库是指控调度平台的公开单仓，用于统一保存设计、Phase 0 技术验证、Phase 1–8 实施方案、源码、契约与测试。仓库已完成文档冻结、Phase 0 技术验证与预检，Phase 1–5 工程实现已闭环，继续推进后续阶段。

## 文档入口

- [文档总索引](docs/README.md)
- [公开单仓与 VS Code 本地开发指南](docs/development/1.0.repository-setup.md)
- [Phase 1 工程基础与通信 SDK 实施方案](docs/development/1.phase1-implementation.md)
- [Phase 0 技术验证报告](docs/records/phase0/0.phase0-validation.md)
- [第一阶段 Phase 0–8 联合审查](docs/records/stage1/1.10.stage1-joint-review.md)
- [工程协作规则](AGENTS.md)
- [开发与验证入口](CONTRIBUTING.md)
- [Phase 1 实施记录](docs/records/phase1/1.phase1-record.md)

设计与验收以 `docs/` 为准。根目录提供项目入口、协作规则、锁定的 workspace 配置及可在 CI 复用的验证入口。

## 快速验证

```bash
uv sync --all-packages --locked
uv run --locked pre-commit run --all-files --show-diff-on-failure
uv run --locked python scripts/check_negative_gates.py
uv run --locked python scripts/check_protos.py origin/main
uv run --locked python scripts/check_contract_type_gates.py
uv build --all-packages --out-dir .artifacts/phase1/dist
uv run --locked python scripts/check_contract_install.py \
  --dist-dir .artifacts/phase1/dist
uv run --locked python scripts/check_phase2_delivery.py \
  --dist-dir .artifacts/phase1/dist
bash scripts/run_coverage_checks.sh origin/main
python3 scripts/check_docs.py
docker compose -f infra/router/compose.yaml config --quiet
```

## 当前状态

- Phase 0：Z1–Z3 通过；Z4 原共用查询入口未通过，摘要与详情双入口方案已冻结，正式服务复验待实施。
- Phase 1：PR01–PR11 已完成统一质量门禁、标准生成契约、Node/UID、Service、LIVE、Action、`SimpleActionServer`、有界运行与访问控制，以及三包 wheel/sdist 独立安装和示例交付。[独立交付示例](examples/phase1/README.md)可从仓库外目录复制运行。
- Phase 2：P2-01–P2-06 已完成公共几何/设备/导航契约、DevKit/Core/Mock 包边界、静态 `FrameGraph`、插件加载、共享发现、统一只读 Service/LIVE、全局设备索引与状态快照，以及五包 wheel/sdist 独立交付和双进程 D12 演示。[Phase 2 独立示例](examples/phase2/README.md)可从仓库外复制运行。
- Phase 3：P3-01–P3-04 已完成五项资源 Service 契约与绑定、单进程内存仲裁、Withdraw/保留期/到期清理、Node 运行时、独立进程入口、mTLS/ACL 分离入口和多进程故障验收。[Resource Manager 示例](examples/resource_manager/README.md)提供配置与启动方式。
- Phase 4：P4-01–P4-04 已实现统一 ActionServer 绑定、设备路由与参数检查、精确 Claim 申请/取消/条件释放、Mock 原始 Frame 导航、会话边界、协作停止与人工确认，以及真实 Resource Manager/Device Manager/测试客户端三进程仲裁、同任务多端点并发、跨任务互斥、跨进程故障注入和双设备并发（A4-01–A4-10）；代码与多进程验证进入 PR 闭环。
- Phase 5：P5-01–P5-06 已实现公共任务消息与绑定、Task DevKit、`TaskRegistry`、内置 `MoveToTask`、独立插件交付验证、任务记录与幂等登记、容量和回收、唯一根 Action 跟踪、提交未知、取消竞争、结果等待与显式刷新、Node 进程装配、五个 Service、`tasks/state` 事件与受控关闭，以及四进程真实仲裁、故障注入、手动时钟和 A5-01–A5-12 回归。
- Phase 6：P6-01–P6-05 已实现 `web_gateway` 公共模型/Protobuf 编解码、静态 Frame 与 Gateway 配置、lifespan 单 Node 装配（8 个 ServiceClient、2 个 LIVE 订阅、0 个 ActionClient）、有界设备/资源聚合、9 个 HTTP 操作、统一任务/设备错误映射、`WS /api/v1/events` 有界广播与慢连接隔离、请求与事件关闭回收，以及 `web/` React/TypeScript 工作台的 HTTP/WS 数据层、任务与设备合并、轨迹、页面骨架和 Vitest 门禁；P6-06–P6-09 仍待实施。
- Phase 7–8：设计与实施方案已冻结，全部工程验收用例仍为 `NOT_STARTED`。
- 仓库预检：已完成，后续工程改动均通过短分支与 PR 合并。
